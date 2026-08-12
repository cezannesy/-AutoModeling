from __future__ import annotations

import asyncio
import json
import os
import posixpath
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..config import settings
from ..database import db, now
from ..schemas import StepStatus, WorkflowCreate, WorkflowStatus
from ..templates import COMPETITIONS, resolve_steps
from .events import hub
from .citations import CitationVerificationRequired
from .lifecycle import WorkflowPausePendingError
from .execution_runtime import (
    StepOverlay,
    finalize_step_commit,
    quarantine_paths,
    recover_workspace_commits,
)
from .policy import policy_for_step
from .process_control import (
    ProcessOwner,
    bind_process_owner,
    cancel_processes,
    reset_process_owner,
)
from .template_assets import stage_skill_library, stage_template_assets
from .workspace_catalog import workspace_catalog


StepRunner = Callable[[dict[str, Any], dict[str, Any]], Awaitable[None]]


class WorkflowStalledError(RuntimeError):
    """A recoverable lack-of-progress condition, not a failed scientific gate."""


def _release_snapshot() -> dict[str, Any]:
    """Return the local source-build identity stored with new workflow runs."""
    return {
        "coreVersion": "source",
        "skillCatalogId": "source-skills",
        "agentContract": "dual-sdk-v1",
        "workflowSchema": 10,
    }


_FORMAL_CODE_FENCE_RE = re.compile(
    r"```\s*(?:python|py|r|matlab|julia|java|c|c\+\+|cpp|csharp|go|rust|bash|powershell)\b",
    re.IGNORECASE,
)
_FORMAL_CODE_LINE_RE = re.compile(
    r"(?m)^\s*(?:from\s+[A-Za-z_][\w.]*\s+import\s+|import\s+[A-Za-z_][\w.]*|"
    r"def\s+[A-Za-z_]\w*\s*\(|class\s+[A-Za-z_]\w*\s*[:(]|if\s+__name__\s*==)",
)
_SOLVER_IMPLEMENTATION_RE = re.compile(
    r"(?i)\b(?:model\.optimi[sz]e|solver\.solve|scipy\.optimize|cvxpy|gurobipy|"
    r"ortools|pulp\.lp|pyomo\.environ)\b"
)
_FORBIDDEN_HANDOFF_KEYS = {
    "code",
    "executable",
    "final_results",
    "final_values",
    "implementation",
    "numeric_results",
    "objective_value",
    "optimal_solution",
    "optimal_value",
    "results",
    "solution_script",
    "solution_values",
    "solver_code",
    "source_code",
}
_CODE_MUTATION_TOOLS = frozenset({"write_file", "replace_text", "apply_patch_batch"})

_SYSTEM_GATE_ARTIFACTS = frozenset(
    {
        "CITATION_VERIFICATION_REPORT.md",
        "FIGURE_MANIFEST.md",
        "figures/FIGURE_MANIFEST.md",
        "paper/DOCUMENT_QUOTA_REPORT.json",
        "paper/DOCUMENT_QUOTA_REPORT.md",
    }
)
_LATEX_CORE_ARTIFACTS = frozenset(
    {
        "paper/main.pdf", "paper/COMPILE_REPORT.md", "paper/main.log",
        "paper/main.aux", "paper/main.out", "paper/main.toc",
        "paper/main.bbl", "paper/main.blg",
    }
)


def _system_artifacts_for_step(step_name: str) -> set[str]:
    result = set(_SYSTEM_GATE_ARTIFACTS)
    if step_name == "auto-paper-improvement-loop":
        result.update(_LATEX_CORE_ARTIFACTS)
    return result

_STEP_GATE_LABELS = {
    "candidate_generation": "候选产物生成",
    "stage_permissions": "阶段权限",
    "required_outputs": "必需产物",
    "stage_contract": "阶段契约",
    "authoritative_execution": "权威隔离执行",
    "semantic_quality": "语义质量与数值",
    "deterministic_delivery": "确定性交付（编译/导出）",
    "feedback": "反馈闭环",
    "atomic_commit": "原子提交",
    "human_checkpoint": "人工检查点",
}

# Post-gate semantic reviewers are advisory: they run the implementer through a
# bounded fix-or-rebut loop, then the workflow proceeds autonomously regardless
# of whether every finding was resolved. Reviewer P0/P1 findings do NOT park the
# run on a human — a false positive from one reviewer must never be able to stop
# the pipeline. The hard safety net remains the deterministic gates (authoritative
# execution receipt, schema, non-finite JSON, required outputs, stage contract),
# which still block. Residual unresolved findings after this many rounds are
# journaled as acknowledged and surfaced in the quality panel, and the run
# continues to the next stage.
MAX_POST_GATE_REPAIR_ROUNDS = 3

# Autonomous compile-repair loop. When the deterministic delivery gate rejects a
# compiled paper for a CONTENT reason the preprocessor cannot fix (a genuinely
# over-wide table, a missing figure, an undefined reference, prose that overflows
# the page), the workflow does not park on a human. It hands the exact compiler
# findings back to the paper WRITER's own root agent as a revision and re-runs
# writer -> compile until the compiler accepts the document. The compiler itself
# is the evidence, so this revision skips the per-item feedback-evidence gate and
# stays pending (the durable "repair in progress" signal) until compile passes.
AUTO_COMPILE_REPAIR_ACTION = "auto_compile_repair"
# A step whose failed gate is repaired by a DIFFERENT step's agent maps here.
# compile/docx have no agent of their own, so their content owner (the writer)
# receives the findings. Every other (agent) step repairs itself.
_COMPILE_TO_WRITER_SKILL = {
    "comp-compile-zh": "comp-paper-zh",
    "comp-compile-en": "comp-paper-en",
    "docx-export": "comp-paper-zh-docx",
    "docx-format-check": "comp-paper-zh-docx",
}
_COMPILE_TO_WRITER_SKILL_EN = {
    "docx-export": "comp-paper-en-docx",
    "docx-format-check": "comp-paper-en-docx",
}
# All business/quality gates route to loop-then-downgrade (never pause). Infra
# faults (candidate_generation SDK death, atomic_commit, post-gate transport)
# are NOT here — those still fail loudly, since no agent edit can fix them.
_GATE_REPAIR_GATES = frozenset(
    {
        "deterministic_delivery",
        "required_outputs",
        "authoritative_execution",
        "semantic_quality",
        "stage_permissions",
        "stage_contract",
        "feedback",
    }
)
GATE_REPAIR_ROUNDS_DEFAULT = 20
# Auto-resume supervisor cap: consecutive no-progress auto-resumes of one
# recoverable pause/stall before it parks for a human (per user's "N then
# pause+alert" choice for a hard-dead transport).
MAX_AUTO_RESUMES = 12


def _record_step_gate(
    workflow_id: str,
    step_name: str,
    gate: str,
    status: str,
    evidence: str,
    *,
    workflow_run_id: str | None = None,
    step_run_id: str | None = None,
) -> None:
    """Persist one deterministic gate result for UI logs and later audits."""

    label = _STEP_GATE_LABELS.get(gate, gate)
    detail = str(evidence).strip()[:2000]
    level = "error" if status == "failed" else "progress"
    db.add_log(workflow_id, step_name, level, f"[门禁] {label}：{status}。{detail}")
    db.append_event(
        workflow_id,
        f"step_gate_{status}",
        level="error" if status == "failed" else "info",
        payload={"step": step_name, "gate": gate, "label": label, "evidence": detail},
        workflow_run_id=workflow_run_id,
        step_run_id=step_run_id,
    )
    if step_run_id and workflow_run_id and gate not in {
        "candidate_generation", "semantic_quality", "atomic_commit"
    }:
        from .gate_registry import gate_engine

        gate_engine.record_result(
            workflow_id=workflow_id,
            step_run_id=step_run_id,
            gate_name=gate,
            status=status,
            evidence=detail,
        )


def _normalized_execution_path(value: Any) -> str:
    normalized = posixpath.normpath(str(value or "").strip().replace("\\", "/"))
    return normalized.removeprefix("./")


def _validate_authoritative_execution_receipt(
    workflow_id: str,
    step_run_id: str,
    receipt: Any,
) -> dict[str, Any]:
    """Validate the persisted receipt without launching a second subprocess."""

    if not isinstance(receipt, dict):
        raise RuntimeError("Authoritative execution receipt is missing")
    execution_id = str(receipt.get("tool_execution_id") or "").strip()
    if not execution_id:
        raise RuntimeError("Authoritative execution receipt has no tool execution id")
    execution = db.one(
        "SELECT rowid AS execution_sequence,* FROM tool_executions "
        "WHERE id=? AND workflow_id=? AND step_run_id=?",
        (execution_id, workflow_id, step_run_id),
    )
    if not execution:
        raise RuntimeError("Authoritative execution receipt does not match this step run")
    kind = str(receipt.get("execution_kind") or "run_python")
    try:
        result = json.loads(execution.get("result_text") or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("Authoritative execution record is not valid JSON") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Authoritative execution record has an invalid shape")
    if kind == "background_job":
        # A long solve that exceeded the 600s sync cap ran via start_python_job /
        # poll_python_job. For comp-code these execute in the SAME isolated clean
        # root as run_clean_python (python_jobs enforces it), so a completed job
        # with exit 0 running code/main.py is equally authoritative. The anchor
        # execution is the terminal poll row.
        if execution.get("tool_name") != "poll_python_job" or execution.get("status") != "completed":
            raise RuntimeError("Authoritative background job did not complete through poll_python_job")
        if type(result.get("exit_code")) is not int or result.get("exit_code") != 0:
            raise RuntimeError("Authoritative background job did not exit successfully")
        # Correlate the poll's job_id back to a start_python_job that ran code/main.py.
        job_id = str(result.get("job_id") or "")
        started = db.all(
            "SELECT arguments,result_text FROM tool_executions WHERE step_run_id=? "
            "AND tool_name='start_python_job' AND status='completed'",
            (step_run_id,),
        )
        matched = False
        for row in started:
            try:
                a = json.loads(row.get("arguments") or "{}")
                r = json.loads(row.get("result_text") or "{}")
            except json.JSONDecodeError:
                continue
            if str(r.get("job_id")) == job_id and _normalized_execution_path(a.get("path")) == "code/main.py":
                matched = True
                break
        if not matched:
            raise RuntimeError("Authoritative background job did not run code/main.py")
    else:
        if execution.get("tool_name") != "run_python" or execution.get("status") != "completed":
            raise RuntimeError("Authoritative execution did not complete through run_python")
        try:
            arguments = json.loads(execution.get("arguments") or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("Authoritative execution record is not valid JSON") from exc
        if not isinstance(arguments, dict):
            raise RuntimeError("Authoritative execution record has an invalid shape")
        if _normalized_execution_path(arguments.get("path")) != "code/main.py":
            raise RuntimeError("Authoritative execution entrypoint is not code/main.py")
        recorded_args = [str(value) for value in arguments.get("args") or ()]
        if recorded_args != [str(value) for value in receipt.get("args") or ()]:
            raise RuntimeError("Authoritative execution arguments do not match the receipt")
        if type(result.get("exit_code")) is not int or result.get("exit_code") != 0:
            raise RuntimeError("Authoritative execution did not exit successfully")
        if result.get("clean_workspace") is not True:
            raise RuntimeError("Authoritative execution was not isolated in a clean workspace")
        result_hash = str(execution.get("result_hash") or "")
        if not result_hash or result_hash != str(receipt.get("result_hash") or ""):
            raise RuntimeError("Authoritative execution receipt integrity check failed")

    later_calls = db.all(
        "SELECT rowid AS execution_sequence,tool_name,arguments FROM tool_executions "
        "WHERE step_run_id=? AND rowid>? ORDER BY rowid",
        (step_run_id, execution["execution_sequence"]),
    )
    for call in later_calls:
        if call.get("tool_name") not in _CODE_MUTATION_TOOLS:
            continue
        try:
            call_arguments = json.loads(call.get("arguments") or "{}")
        except json.JSONDecodeError:
            call_arguments = {}
        if isinstance(call_arguments, dict) and _normalized_execution_path(
            call_arguments.get("path")
        ).startswith("code/"):
            raise RuntimeError("Code changed after the authoritative execution receipt was issued")
    return dict(receipt)


def _contains_formal_solver_code(text: str) -> bool:
    return bool(
        _FORMAL_CODE_FENCE_RE.search(text)
        or _FORMAL_CODE_LINE_RE.search(text)
        or _SOLVER_IMPLEMENTATION_RE.search(text)
    )


def _validate_handoff_scope(value: Any, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, dict):
        for raw_key, nested in value.items():
            key = re.sub(r"[^a-z0-9]+", "_", str(raw_key).strip().lower()).strip("_")
            current = (*path, key)
            if key in _FORBIDDEN_HANDOFF_KEYS or key.endswith(("_source_code", "_solver_code", "_script")):
                raise RuntimeError(
                    "Modeling StageHandoff contains formal implementation or final-result field: "
                    + ".".join(current)
                )
            _validate_handoff_scope(nested, current)
        return
    if isinstance(value, list):
        for index, nested in enumerate(value):
            _validate_handoff_scope(nested, (*path, str(index)))
        return
    if isinstance(value, str):
        if _contains_formal_solver_code(value):
            raise RuntimeError("Modeling StageHandoff contains executable solver code")


@dataclass
class WorkflowControl:
    resume_event: asyncio.Event = field(default_factory=asyncio.Event)
    checkpoint_event: asyncio.Event = field(default_factory=asyncio.Event)
    stop_requested: bool = False
    pause_pending: bool = False
    workflow_run_id: str | None = None

    def __post_init__(self) -> None:
        self.resume_event.set()


class WorkflowEngine:
    def __init__(self) -> None:
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.controls: dict[str, WorkflowControl] = {}
        # Background pause-escalation tasks: hard-interrupt a wedged turn if it
        # does not reach a cooperative safe_point within the grace window.
        self._pause_escalations: dict[str, asyncio.Task[None]] = {}
        # Grace before a cooperative pause escalates to a hard interrupt.
        self._pause_grace_seconds = 8.0
        self.runner: StepRunner | None = None
        self._watchdog: asyncio.Task[None] | None = None
        # Auto-resume supervisor state: how many consecutive times each workflow
        # was auto-resumed from a recoverable pause/stall without making forward
        # progress, and the (status, step) fingerprint used to detect progress.
        # Bounds runaway retries so a truly-wedged transport parks for a human
        # instead of burning tokens forever.
        self._auto_resume_counts: dict[str, int] = {}
        self._auto_resume_marks: dict[str, str] = {}

    async def startup(self, *, recover: bool = True) -> None:
        """Initialize the local workflow engine and recovery watchdog."""
        if recover:
            await self.recover_incomplete()
        if not self._watchdog or self._watchdog.done():
            self._watchdog = asyncio.create_task(self._watchdog_loop(), name="workflow-watchdog")

    async def shutdown(self) -> None:
        if self._watchdog and not self._watchdog.done():
            self._watchdog.cancel()
        active = [task for task in self.tasks.values() if not task.done()]
        for task in active:
            task.cancel()
        await cancel_processes(reason="engine_shutdown")
        from .sdk_runtime import agent_host
        await agent_host.close()
        if active:
            await asyncio.gather(*active, return_exceptions=True)

    async def recover_incomplete(self) -> None:
        compatible: list[dict[str, Any]] = []
        for workflow in db.all(
            "SELECT id,workspace_dir,status FROM workflows"
        ):
            compatible.append(workflow)
            # Crash recovery ONLY. The watchdog re-enters recover_incomplete
            # every 60s while the app runs, so rolling back here unconditionally
            # races a live commit: overlay.commit() runs in a worker thread and
            # its step is still 'running', which recover_workspace_commits reads
            # as an unacknowledged journal — it then restores files, invalidates
            # artifact versions and rmtree's the very overlay being committed.
            # That surfaces as a spurious mid-commit FileNotFoundError or, worse,
            # a workspace whose recorded content hash no longer matches the file,
            # which the NEXT step reports as "Concurrent workspace change
            # detected". A workflow whose task is alive owns its own commits.
            live_task = self.tasks.get(str(workflow["id"]))
            if live_task and not live_task.done():
                continue
            recovered_commits = recover_workspace_commits(
                Path(workflow["workspace_dir"]), workflow["id"]
            )
            if recovered_commits["rolled_back"]:
                db.add_log(
                    workflow["id"],
                    None,
                    "warning",
                    "Recovered interrupted artifact commit(s): "
                    + ", ".join(recovered_commits["rolled_back"]),
                )
        for row in (item for item in compatible if item.get("status") == "running"):
            task = self.tasks.get(row["id"])
            if task and not task.done():
                continue
            db.add_log(row["id"], None, "warning", "检测到中断的运行任务，已自动恢复")
            interrupted = db.all(
                "SELECT id,overlay_dir FROM step_runs WHERE workflow_id=? AND status='running'",
                (row["id"],),
            )
            db.execute(
                "UPDATE step_runs SET status='interrupted',error_message=?,completed_at=?,updated_at=? "
                "WHERE workflow_id=? AND status='running'",
                ("Recovered after application restart; draft preserved", now(), now(), row["id"]),
            )
            # SDK Host termination can leave reviewer/session rows marked
            # running even though their process no longer exists.  Preserve
            # completed rows for cache reuse and only interrupt genuinely
            # unfinished work so recovery can resume the missing role once.
            db.execute(
                "UPDATE agent_sessions SET state='interrupted',updated_at=? "
                "WHERE workflow_id=? AND state='running'",
                (now(), row["id"]),
            )
            db.execute(
                "UPDATE subagent_runs SET status='interrupted',completed_at=? "
                "WHERE workflow_id=? AND status='running'",
                (now(), row["id"]),
            )
            # A tool_executions row is written 'running' by the MCP subprocess
            # and only that subprocess ever finalises it. Killing the app (or a
            # hard pause) mid-tool strands the row forever, and
            # _candidate_tools_are_safely_persisted counts any non-terminal row,
            # so it returns False for that step_run permanently: validated
            # candidates can never be reused and terminal-frame salvage stays
            # disabled, making every restart re-run finished work.
            db.execute(
                "UPDATE tool_executions SET status='interrupted',completed_at=COALESCE(completed_at,?) "
                "WHERE workflow_id=? AND status NOT IN ('completed','failed')",
                (now(), row["id"]),
            )
            db.execute(
                "UPDATE workflow_runs SET status='interrupted',error_message=?,completed_at=?,updated_at=? "
                "WHERE workflow_id=? AND status IN ('queued','running')",
                ("Recovered after application restart", now(), now(), row["id"]),
            )
            db.execute(
                "UPDATE workflow_steps SET status=?,started_at=NULL,error_message=NULL "
                "WHERE workflow_id=? AND status=?",
                (StepStatus.pending, row["id"], StepStatus.running),
            )
            db.add_log(
                row["id"], None, "warning",
                f"Recovered {len(interrupted)} interrupted step run(s); uncommitted drafts were preserved",
            )
            latest_run = db.one(
                "SELECT id FROM workflow_runs WHERE workflow_id=? AND status='interrupted' "
                "ORDER BY attempt DESC LIMIT 1",
                (row["id"],),
            )
            control = self.controls.setdefault(str(row["id"]), WorkflowControl())
            control.workflow_run_id = str(latest_run["id"]) if latest_run else None
            await self.start(row["id"], trigger="recovery")

        await self._auto_resume_recoverable(compatible)

    # Pause reasons a human (or an external event) must clear — the supervisor
    # never auto-resumes these. Everything else that paused/stalled is treated as
    # a transient fault and auto-resumed.
    _TERMINAL_PAUSE_REASONS = ("user_requested",)

    async def _auto_resume_recoverable(self, workflows: list[dict[str, Any]]) -> None:
        """Auto-resume workflows stuck in a recoverable pause/stall.

        This is the keystone that makes an unattended 100-problem run continue
        past an agent transport stall or any recoverable business pause: the
        60s watchdog re-resumes them through the tested resume() path. Terminal
        reasons (billing, user-requested) and pending human checkpoints are left
        alone. A per-workflow counter bounds retries — after
        MAX_AUTO_RESUMES without progress the workflow parks with a loud warning
        so a real dead-end surfaces instead of looping forever.
        """
        for workflow in workflows:
            workflow_id = str(workflow["id"])
            current = db.workflow(workflow_id)
            if not current or current.get("status") not in {
                WorkflowStatus.paused, WorkflowStatus.stalled
            }:
                self._auto_resume_counts.pop(workflow_id, None)
                self._auto_resume_marks.pop(workflow_id, None)
                continue
            reason = str(current.get("pause_reason") or "")
            if any(reason.startswith(term) for term in self._TERMINAL_PAUSE_REASONS):
                continue  # billing / user-requested — needs a human, never auto-resume
            if self._pending_checkpoint(workflow_id):
                continue  # citation/approval checkpoint — resume() would refuse anyway
            task = self.tasks.get(workflow_id)
            if task and not task.done():
                continue  # already running its own recovery
            # Progress fingerprint: if the same step is stuck in the same state
            # across supervisor passes, we are not advancing — count toward the cap.
            active_step = next(
                (s for s in current.get("steps", []) if s["status"] not in {
                    StepStatus.completed, StepStatus.skipped
                }),
                None,
            )
            mark = f"{current.get('status')}::{(active_step or {}).get('skill_name')}::" + str(
                (active_step or {}).get("id")
            )
            if self._auto_resume_marks.get(workflow_id) == mark:
                self._auto_resume_counts[workflow_id] = self._auto_resume_counts.get(workflow_id, 0) + 1
            else:
                self._auto_resume_marks[workflow_id] = mark
                self._auto_resume_counts[workflow_id] = 1
            attempts = self._auto_resume_counts[workflow_id]
            if attempts > MAX_AUTO_RESUMES:
                db.add_log(
                    workflow_id, None, "warning",
                    f"自动恢复已尝试 {MAX_AUTO_RESUMES} 次仍未推进（{reason or current.get('status')}），"
                    "保持暂停并等待人工介入，避免无限重试。",
                )
                continue
            db.add_log(
                workflow_id, None, "info",
                f"检测到可恢复的暂停/卡顿（{reason or current.get('status')}），自动恢复运行（第 {attempts} 次）。",
            )
            try:
                await self.resume(workflow_id)
            except Exception as exc:  # a resume failure must not kill the watchdog
                db.add_log(workflow_id, None, "warning", f"自动恢复失败，将在下一轮重试：{exc}")

    async def _watchdog_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(60)
                await self.recover_incomplete()
        except asyncio.CancelledError:
            return

    def create(self, request: WorkflowCreate) -> dict[str, Any]:
        if request.template not in COMPETITIONS:
            raise KeyError(request.template)
        workflow_id = uuid.uuid4().hex[:12]
        workspace = settings.workspaces_dir / workflow_id
        for directory in (workspace / "user_data", workspace / "code", workspace / "figures", workspace / "paper"):
            directory.mkdir(parents=True, exist_ok=True)
        template_assets = stage_template_assets(request.template, workspace)
        stage_skill_library(workspace)
        timestamp = now()
        release = _release_snapshot()
        db.execute(
            """INSERT INTO workflows(id,template,title,params,status,current_step,workspace_dir,
               enable_checkpoints,provider_group,agent_runtime,runtime_snapshot,skill_catalog_id,
               created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                workflow_id,
                request.template,
                request.title,
                json.dumps(request.params, ensure_ascii=False),
                WorkflowStatus.pending,
                None,
                str(workspace),
                int(request.enable_checkpoints),
                request.provider_group,
                request.agent_runtime,
                json.dumps(
                    {
                        "provider_group": request.provider_group,
                        "runtime": request.agent_runtime,
                        "context_window": 1_000_000 if request.provider_group == "claude" else 270_000,
                        "context_window_source": "group_default",
                    },
                    ensure_ascii=False,
                ),
                str(release.get("skillCatalogId") or "source-skills"),
                timestamp,
                timestamp,
            ),
        )
        rows = []
        for order, step in enumerate(resolve_steps(request.template, request.params), 1):
            rows.append(
                (
                    workflow_id,
                    step.skill_name,
                    step.display_name,
                    order,
                    StepStatus.pending,
                    int(step.checkpoint_type is not None),
                    step.checkpoint_type,
                    json.dumps(step.output_files, ensure_ascii=False),
                    step.primary_output,
                )
            )
        db.execute_many(
            """INSERT INTO workflow_steps(workflow_id,skill_name,display_name,step_order,status,
               has_checkpoint,checkpoint_type,output_files,primary_output) VALUES(?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        db.add_log(workflow_id, None, "info", f"已创建 {COMPETITIONS[request.template].name} 工作流")
        if template_assets:
            db.add_log(workflow_id, None, "info", f"已载入 {len(template_assets)} 个竞赛排版资源")
        return db.workflow(workflow_id) or {}

    async def start(self, workflow_id: str, trigger: str = "start") -> None:
        workflow = db.workflow(workflow_id)
        if not workflow:
            raise KeyError(workflow_id)
        # Provision the reference skill library for workflows whose workspace
        # predates the feature (or a newly-added playbook). Idempotent + best-effort
        # so recovery/start of an old workflow gets the library instead of dangling
        # capability pointers. (resume() re-stages separately; it bypasses start().)
        try:
            stage_skill_library(Path(workflow["workspace_dir"]))
        except Exception:
            pass
        task = self.tasks.get(workflow_id)
        if task and not task.done():
            if workflow["status"] in {WorkflowStatus.paused, WorkflowStatus.stalled}:
                await self.resume(workflow_id)
                return
            raise RuntimeError("工作流已经在运行")
        control = self.controls.setdefault(workflow_id, WorkflowControl())
        control.stop_requested = False
        control.pause_pending = False
        control.resume_event.set()
        # Starting a fresh run means we are explicitly NOT pausing. Clear the
        # DURABLE pause flag too, not just the in-memory one. Previously start()
        # cleared only control.pause_pending; if the user paused (DB
        # pause_pending=1) and then hit start within the 8s escalation grace, the
        # escalation saw the in-memory flag cleared and returned early WITHOUT
        # writing DB pause_pending=0 — orphaning the flag. lifecycle.before_model
        # then rejected every model turn ("Workflow pause is pending before
        # model"), the candidate_generation gate exhausted, and the workflow
        # failed unrecoverably (a failed workflow is not auto-recovered, and a
        # re-start hit the same orphaned flag). resume() already clears the DB
        # flag; start() must too.
        escalation = self._pause_escalations.pop(workflow_id, None)
        if escalation and not escalation.done():
            escalation.cancel()
        db.execute(
            "UPDATE workflows SET pause_pending=0,pause_reason=NULL,updated_at=? WHERE id=?",
            (now(), workflow_id),
        )
        if not control.workflow_run_id:
            workflow_run = None
            if trigger in {"recovery", "resume"}:
                workflow_run = db.one(
                    "SELECT * FROM workflow_runs WHERE workflow_id=? "
                    "AND status IN ('interrupted','paused','stalled') ORDER BY attempt DESC LIMIT 1",
                    (workflow_id,),
                )
            if workflow_run is None:
                workspace_version = workspace_catalog.current_version(
                    workflow_id, Path(workflow["workspace_dir"])
                )
                workflow_run = db.create_workflow_run(
                    workflow_id,
                    trigger=trigger,
                    status="queued",
                    input_hash=f"workspace-version:{workspace_version}",
                )
            control.workflow_run_id = str(workflow_run["id"])
        from .execution_config import create_execution_revision

        create_execution_revision(workflow, str(control.workflow_run_id))
        self.tasks[workflow_id] = asyncio.create_task(self._run(workflow_id), name=f"workflow-{workflow_id}")

    async def pause(self, workflow_id: str) -> None:
        control = self.controls.setdefault(workflow_id, WorkflowControl())
        control.pause_pending = True
        control.resume_event.clear()
        db.execute(
            "UPDATE workflows SET pause_pending=1,pause_reason=?,updated_at=? WHERE id=?",
            ("user_requested", now(), workflow_id),
        )
        db.add_log(workflow_id, None, "info", "用户暂停工作流")
        task = self.tasks.get(workflow_id)
        await hub.publish(
            workflow_id,
            {"type": "workflow_pause_requested", "workflow_id": workflow_id},
        )
        if not task or task.done():
            await self.safe_point(workflow_id, None, "idle")
            return
        # pause() returns immediately (the cooperative safe_point path is
        # unchanged). But a running turn may be wedged in a long tool/gateway
        # wait and never reach a safe_point — that is why the pause button looked
        # dead. Escalate in the background: if the workflow has not parked itself
        # within the grace window, hard-interrupt the live SDK session and cancel
        # the task so pause ALWAYS takes effect. The in-flight step is left
        # resumable, so Resume re-runs exactly that interrupted unit from the
        # durable journal (see resume()/_latest_resumable_step_run).
        existing = self._pause_escalations.get(workflow_id)
        if not existing or existing.done():
            self._pause_escalations[workflow_id] = asyncio.create_task(
                self._escalate_pause(workflow_id, self._pause_grace_seconds),
                name=f"pause-escalate-{workflow_id}",
            )

    async def _escalate_pause(self, workflow_id: str, grace_seconds: float = 8.0) -> None:
        deadline = asyncio.get_event_loop().time() + grace_seconds
        while asyncio.get_event_loop().time() < deadline:
            control = self.controls.get(workflow_id)
            if control is None or not control.pause_pending:
                return  # resumed or already handled
            row = db.one("SELECT status FROM workflows WHERE id=?", (workflow_id,)) or {}
            if row.get("status") == WorkflowStatus.paused:
                return  # cooperative safe_point won — clean pause, nothing to do
            await asyncio.sleep(0.3)
        # Grace expired and still not parked: the turn is wedged. Force it.
        control = self.controls.get(workflow_id)
        if control is None or not control.pause_pending:
            return
        await self._interrupt_active_sessions(workflow_id)
        # Mark the in-flight step_run resumable NOW (an external cancel leaves it
        # 'running', which _latest_resumable_step_run would not pick up).
        db.execute(
            "UPDATE step_runs SET status='paused',pause_pending=0,updated_at=? "
            "WHERE workflow_id=? AND status='running'",
            (now(), workflow_id),
        )
        task = self.tasks.get(workflow_id)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await cancel_processes(workflow_id=workflow_id, reason="workflow_paused")
        if not control.pause_pending:
            return  # a concurrent resume raced us; leave it running
        db.execute(
            "UPDATE workflows SET status=?,pause_pending=0,updated_at=? WHERE id=?",
            (WorkflowStatus.paused, now(), workflow_id),
        )
        db.add_log(workflow_id, None, "info", "工作流已暂停（已中断当前调用，可无缝继续）")
        await hub.publish(workflow_id, {"type": "workflow_paused", "workflow_id": workflow_id, "safe_point": "interrupted"})

    async def _interrupt_active_sessions(self, workflow_id: str) -> None:
        """Best-effort interrupt of the workflow's live root SDK session(s)."""
        rows = db.all(
            "SELECT sdk_session_id FROM agent_sessions WHERE workflow_id=? AND is_root=1 "
            "AND state='running' AND sdk_session_id IS NOT NULL ORDER BY rowid DESC LIMIT 4",
            (workflow_id,),
        )
        if not rows:
            return
        from .sdk_runtime import _interrupt_unresponsive_session

        for row in rows:
            try:
                await _interrupt_unresponsive_session(str(row["sdk_session_id"]))
            except Exception:
                continue

    async def resume(self, workflow_id: str) -> None:
        workflow = db.workflow(workflow_id)
        if not workflow:
            raise KeyError(workflow_id)
        # Workflows created before the .skill-library feature (or whose workspace
        # predates a newly-added playbook) have no workspace/.skill-library dir, so
        # capability_brief's "➜ .skill-library/<name>/SKILL.md" pointers dangle and
        # read_file fails — the agent silently loses the guidance. Re-stage here so
        # resuming an old workflow provisions the library. stage_skill_library is
        # idempotent (copies only missing/changed files), so this is safe every resume.
        try:
            stage_skill_library(Path(workflow["workspace_dir"]))
        except Exception:  # best-effort; never block resume on a staging hiccup
            pass
        control = self.controls.setdefault(workflow_id, WorkflowControl())
        control.pause_pending = False
        db.execute(
            "UPDATE workflows SET pause_pending=0,pause_reason=NULL,updated_at=? WHERE id=?",
            (now(), workflow_id),
        )
        control.resume_event.set()
        if workflow["status"] in {WorkflowStatus.paused, WorkflowStatus.stalled} and not self._pending_checkpoint(workflow_id):
            db.execute("UPDATE workflows SET status=?,updated_at=? WHERE id=?", (WorkflowStatus.running, now(), workflow_id))
        task = self.tasks.get(workflow_id)
        # A safe resume is the only boundary where a user's newly selected API
        # mode/bindings may become effective.  The revision builder is
        # signature based, so an unchanged configuration keeps the original
        # SDK session and does not create a redundant revision.
        from .execution_config import create_execution_revision

        run_id = control.workflow_run_id
        if not run_id:
            latest = db.one(
                "SELECT id FROM workflow_runs WHERE workflow_id=? ORDER BY attempt DESC LIMIT 1",
                (workflow_id,),
            )
            run_id = str(latest["id"]) if latest else None
            control.workflow_run_id = run_id
        if run_id:
            create_execution_revision(workflow, run_id)
        if not task or task.done():
            self.tasks[workflow_id] = asyncio.create_task(self._run(workflow_id), name=f"workflow-{workflow_id}")
        await hub.publish(workflow_id, {"type": "workflow_resumed", "workflow_id": workflow_id})

    async def safe_point(
        self,
        workflow_id: str,
        step_run_id: str | None,
        phase: str,
    ) -> None:
        """Persist a complete boundary and honor a pending safe-pause request."""

        timestamp = now()
        if step_run_id:
            event = db.one(
                "SELECT COALESCE(MAX(id),0) AS id FROM runtime_events "
                "WHERE workflow_id=? AND session_id IN "
                "(SELECT id FROM agent_sessions WHERE step_run_id=?)",
                (workflow_id, step_run_id),
            )
            db.execute(
                "UPDATE step_runs SET last_safe_point=?,last_safe_event_id=?,"
                "last_productive_activity_at=?,updated_at=? WHERE id=?",
                (phase, int((event or {}).get("id") or 0), timestamp, timestamp, step_run_id),
            )

        control = self.controls.setdefault(workflow_id, WorkflowControl())
        row = db.one("SELECT pause_pending FROM workflows WHERE id=?", (workflow_id,)) or {}
        if not control.pause_pending and not bool(row.get("pause_pending")):
            return

        control.pause_pending = True
        control.resume_event.clear()
        db.execute(
            "UPDATE workflows SET status=?,pause_pending=0,last_activity_at=?,updated_at=? WHERE id=?",
            (WorkflowStatus.paused, timestamp, timestamp, workflow_id),
        )
        if control.workflow_run_id:
            db.execute(
                "UPDATE workflow_runs SET status='paused',updated_at=? WHERE id=?",
                (timestamp, control.workflow_run_id),
            )
        if step_run_id:
            db.execute(
                "UPDATE step_runs SET status='paused',pause_pending=0,last_safe_point=?,"
                "pending_action=COALESCE(pending_action,'resume_sdk_session'),updated_at=? WHERE id=?",
                (phase, timestamp, step_run_id),
            )
        db.add_log(workflow_id, None, "info", f"Workflow paused safely after {phase}")
        await hub.publish(
            workflow_id,
            {"type": "workflow_paused", "workflow_id": workflow_id, "safe_point": phase},
        )
        if step_run_id is None:
            return
        await control.resume_event.wait()
        if control.stop_requested:
            raise asyncio.CancelledError

        control.pause_pending = False
        resumed_at = now()
        db.execute(
            "UPDATE workflows SET status=?,pause_pending=0,pause_reason=NULL,updated_at=? WHERE id=?",
            (WorkflowStatus.running, resumed_at, workflow_id),
        )
        if control.workflow_run_id:
            db.execute(
                "UPDATE workflow_runs SET status='running',updated_at=? WHERE id=?",
                (resumed_at, control.workflow_run_id),
            )
        if step_run_id:
            db.execute(
                "UPDATE step_runs SET status='running',pause_pending=0,"
                "resume_count=resume_count+1,updated_at=? WHERE id=?",
                (resumed_at, step_run_id),
            )

    async def stop(self, workflow_id: str) -> None:
        control = self.controls.setdefault(workflow_id, WorkflowControl())
        control.stop_requested = True
        control.resume_event.set()
        control.checkpoint_event.set()
        task = self.tasks.get(workflow_id)
        if task and not task.done():
            task.cancel()
        await cancel_processes(workflow_id=workflow_id, reason="workflow_stopped")
        if task and task is not asyncio.current_task():
            await asyncio.gather(task, return_exceptions=True)
        if control.workflow_run_id:
            db.execute(
                "UPDATE workflow_runs SET status='paused',updated_at=? "
                "WHERE id=? AND status IN ('queued','running')",
                (now(), control.workflow_run_id),
            )
        db.execute("UPDATE workflows SET status=?,updated_at=? WHERE id=?", (WorkflowStatus.paused, now(), workflow_id))

    def _reset_workspace_for_restart(self, workflow: dict[str, Any]) -> int:
        """Clear generated files before a full restart, preserving only user inputs.

        A restart begins a fresh run from step one, so leftover artifacts from the
        previous run (PROBLEM_ANALYSIS.md, code/**, figures/**, paper/**, .mas/**,
        .feedback/**) must not linger on disk and be mistaken for new outputs. Only
        ``user_data`` (the user-provided problem statement and datasets) survives;
        the standard directories and template assets are then re-staged exactly as
        ``create`` seeds them.
        """
        # Terminate any detached background jobs before clearing files so a
        # long-running job cannot keep writing into a workspace being reset.
        from .python_jobs import stop_workflow_jobs

        stop_workflow_jobs(str(workflow["id"]))
        workspace = Path(workflow["workspace_dir"])
        if not workspace.is_dir():
            return 0
        removed = 0
        for entry in workspace.iterdir():
            if entry.name == "user_data":
                continue
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
            except OSError:
                # A locked/absent path must not abort the restart; the fresh run
                # recreates its own outputs regardless.
                continue
        for directory in ("user_data", "code", "figures", "paper"):
            (workspace / directory).mkdir(parents=True, exist_ok=True)
        stage_template_assets(str(workflow["template"]), workspace)
        stage_skill_library(workspace)
        # The 正式产物区 (official artifacts) lists from the workspace catalog
        # (workspace_files rows), not the filesystem. Deleting files on disk does
        # not by itself retract their catalog rows, so a full-scan reconcile must
        # run here to mark the previous run's generated artifacts is_deleted=1 and
        # re-index the freshly staged template assets. Without it the UI keeps
        # showing stale MODELING_REPORT.md / RESULTS.md / code/** / figures/**.
        workspace_catalog.refresh(str(workflow["id"]), workspace, reason="workflow_restart")
        return removed

    async def restart(self, workflow_id: str) -> None:
        await self.stop(workflow_id)
        workflow = db.workflow(workflow_id)
        if not workflow:
            raise KeyError(workflow_id)
        removed = self._reset_workspace_for_restart(workflow)
        if removed:
            db.add_log(
                workflow_id, None, "info",
                f"重启工作流：已清理上一次运行的 {removed} 个工作区条目（保留 user_data 输入）",
            )
        self._invalidate_from_order(workflow_id, 1, "workflow_restart")
        db.execute(
            "UPDATE checkpoints SET status='superseded',resolved_at=COALESCE(resolved_at,?) "
            "WHERE workflow_id=? AND status='pending'",
            (now(), workflow_id),
        )
        # ``stop`` deliberately leaves a resumable pause marker.  A restart is
        # different: it creates a fresh run from step one, so carrying that
        # marker into lifecycle.before_model makes the first new turn fail
        # immediately with "pause is pending".
        db.execute(
            "UPDATE workflows SET status=?,current_step=NULL,pause_pending=0,"
            "pause_reason=NULL,updated_at=? WHERE id=?",
            (WorkflowStatus.pending, now(), workflow_id),
        )
        self.controls[workflow_id] = WorkflowControl()
        await self.start(workflow_id, trigger="restart")

    async def rerun_step(self, workflow_id: str, skill_name: str) -> None:
        row = db.one(
            "SELECT * FROM workflow_steps WHERE workflow_id=? AND skill_name=?", (workflow_id, skill_name)
        )
        if not row:
            raise KeyError(skill_name)
        task = self.tasks.get(workflow_id)
        if task and not task.done():
            await self.stop(workflow_id)
        self._invalidate_from_order(workflow_id, int(row["step_order"]), f"rerun:{skill_name}")
        db.execute(
            "UPDATE workflows SET status=?,current_step=?,updated_at=? WHERE id=?",
            (WorkflowStatus.pending, skill_name, now(), workflow_id),
        )
        self.controls[workflow_id] = WorkflowControl()
        await self.start(workflow_id, trigger=f"rerun:{skill_name}")

    def _invalidate_from_order(self, workflow_id: str, step_order: int, reason: str) -> None:
        workflow = db.workflow(workflow_id)
        if not workflow:
            raise KeyError(workflow_id)
        affected = [step for step in workflow["steps"] if int(step["step_order"]) >= step_order]
        names = [str(step["skill_name"]) for step in affected]
        paths: set[str] = set()
        for step in affected:
            paths.update(str(item) for item in step["output_files"])
        placeholders = ",".join("?" for _ in names)
        if names:
            versions = db.all(
                "SELECT DISTINCT av.file_path FROM artifact_versions av "
                "JOIN step_runs sr ON sr.id=av.step_run_id "
                f"WHERE av.workflow_id=? AND sr.step_name IN ({placeholders}) AND av.state='committed'",
                (workflow_id, *names),
            )
            paths.update(str(row["file_path"]) for row in versions)
            db.execute(
                "UPDATE artifact_versions SET state='invalidated',invalidated_at=? "
                "WHERE workflow_id=? AND state='committed' AND step_run_id IN "
                f"(SELECT id FROM step_runs WHERE workflow_id=? AND step_name IN ({placeholders}))",
                (now(), workflow_id, workflow_id, *names),
            )

        workspace = Path(workflow["workspace_dir"])
        expanded: set[str] = set()
        for pattern in paths:
            if any(token in pattern for token in ("*", "?", "[")):
                expanded.update(path.relative_to(workspace).as_posix() for path in workspace.glob(pattern))
            else:
                expanded.add(pattern)
        quarantine_paths(workspace, workflow_id, expanded, reason)
        db.execute(
            "UPDATE workflow_steps SET status=?,started_at=NULL,completed_at=NULL,error_message=NULL "
            "WHERE workflow_id=? AND step_order>=?",
            (StepStatus.pending, workflow_id, step_order),
        )
        if names:
            db.execute(
                "UPDATE checkpoints SET status='superseded',resolved_at=COALESCE(resolved_at,?) "
                f"WHERE workflow_id=? AND status='pending' AND step_name IN ({placeholders})",
                (now(), workflow_id, *names),
            )
        db.append_event(
            workflow_id,
            "downstream_invalidated",
            level="warning",
            payload={"reason": reason, "from_order": step_order, "steps": names, "paths": sorted(expanded)},
        )

    async def resolve_checkpoint(self, workflow_id: str, action: str, data: dict[str, Any]) -> None:
        await self._resolve_checkpoint_v3(workflow_id, action, data)
        return
        checkpoint = self._pending_checkpoint(workflow_id)
        if not checkpoint:
            raise RuntimeError("没有待处理检查点")
        if checkpoint["checkpoint_type"] == "citation_verification" and action in {"approve", "skip"}:
            unresolved = db.one(
                """SELECT COUNT(*) AS count FROM citation_records
                   WHERE workflow_id=? AND status NOT IN ('verified','deleted')""",
                (workflow_id,),
            )
            if unresolved and int(unresolved["count"]) > 0:
                raise RuntimeError("Unverified citations must be confirmed, deleted, or rechecked first")
            action = "retry"
        response = {"action": action, "data": data}
        db.execute(
            "UPDATE checkpoints SET response=?,status='resolved',resolved_at=? WHERE id=?",
            (json.dumps(response, ensure_ascii=False), now(), checkpoint["id"]),
        )
        if data:
            workflow = db.workflow(workflow_id)
            if workflow:
                feedback_dir = Path(workflow["workspace_dir"]) / ".feedback"
                feedback_dir.mkdir(exist_ok=True)
                (feedback_dir / f"{checkpoint['step_name']}.json").write_text(
                    json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        control = self.controls.setdefault(workflow_id, WorkflowControl())
        control.checkpoint_event.set()
        task = self.tasks.get(workflow_id)
        if not task or task.done():
            await self.resume(workflow_id)

    async def _resolve_checkpoint_v3(
        self, workflow_id: str, action: str, data: dict[str, Any]
    ) -> None:
        checkpoint = self._pending_checkpoint(workflow_id)
        if not checkpoint:
            raise RuntimeError("No pending checkpoint")

        requested_action = action
        if action in {"feedback", "retry"}:
            action = "revise"
        feedback = str(data.get("feedback") or data.get("comment") or "").strip()
        citation_recheck = checkpoint["checkpoint_type"] == "citation_verification"
        if citation_recheck:
            unresolved = db.one(
                "SELECT COUNT(*) AS count FROM citation_records "
                "WHERE workflow_id=? AND status NOT IN ('verified','deleted')",
                (workflow_id,),
            )
            if unresolved and int(unresolved["count"]) > 0:
                raise RuntimeError("Unverified citations must be confirmed, deleted, or rechecked first")
            # Citation handling changes the ledger, not necessarily the paper. Re-run the
            # deterministic delivery gate without creating a feedback revision that would
            # require an Agent-authored .mas/revisions evidence file.
            action = "retry"
            data = {**data, "citation_recheck": True}
        if action == "revise" and not feedback:
            if requested_action == "retry":
                feedback = "Re-run this step and revalidate every required output."
            else:
                raise RuntimeError("Revision feedback cannot be empty")

        response = {"action": action, "data": data}
        revision_id: str | None = None
        with db.connect() as conn:
            current = conn.execute(
                "SELECT status FROM checkpoints WHERE id=?", (checkpoint["id"],)
            ).fetchone()
            if not current or current["status"] != "pending":
                raise RuntimeError("Checkpoint was already resolved")
            if action == "revise" and not citation_recheck:
                revision_id = f"revision_{uuid.uuid4().hex}"
                row = conn.execute(
                    "SELECT COALESCE(MAX(revision_no),0)+1 FROM step_revisions "
                    "WHERE workflow_id=? AND step_name=?",
                    (workflow_id, checkpoint["step_name"]),
                ).fetchone()
                revision_no = int(row[0])
                conn.execute(
                    "INSERT INTO step_revisions(id,workflow_id,step_name,checkpoint_id,revision_no,action,feedback,status,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        revision_id,
                        workflow_id,
                        checkpoint["step_name"],
                        checkpoint["id"],
                        revision_no,
                        "revise",
                        feedback,
                        "pending",
                        now(),
                    ),
                )
                conn.execute(
                    "INSERT INTO checkpoint_feedback(id,revision_id,item_order,feedback_text,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (f"feedback_{uuid.uuid4().hex}", revision_id, 1, feedback, now()),
                )
                response["revision_id"] = revision_id
            cursor = conn.execute(
                "UPDATE checkpoints SET response=?,status='resolved',resolved_at=? "
                "WHERE id=? AND status='pending'",
                (json.dumps(response, ensure_ascii=False), now(), checkpoint["id"]),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Checkpoint was resolved concurrently")

        db.append_event(
            workflow_id,
            "checkpoint_resolved",
            payload={
                "checkpoint_id": checkpoint["id"],
                "step": checkpoint["step_name"],
                "action": action,
                "revision_id": revision_id,
            },
        )
        control = self.controls.setdefault(workflow_id, WorkflowControl())
        control.checkpoint_event.set()
        task = self.tasks.get(workflow_id)
        if not task or task.done():
            await self.resume(workflow_id)

    async def _run(self, workflow_id: str) -> None:
        control = self.controls.setdefault(workflow_id, WorkflowControl())
        if not control.workflow_run_id:
            workflow = db.workflow(workflow_id)
            if not workflow:
                return
            workflow_run = db.create_workflow_run(
                workflow_id,
                trigger="resume",
                status="queued",
                input_hash="workspace-version:" + str(
                    workspace_catalog.current_version(
                        workflow_id, Path(workflow["workspace_dir"])
                    )
                ),
            )
            control.workflow_run_id = str(workflow_run["id"])
        workflow_run_id = control.workflow_run_id
        try:
            db.execute(
                "UPDATE workflow_runs SET status='running',started_at=COALESCE(started_at,?),updated_at=? WHERE id=?",
                (now(), now(), workflow_run_id),
            )
            # Belt-and-suspenders: the driver loop is now actively running this
            # workflow, which is by definition mutually exclusive with a pending
            # pause. Clear BOTH the durable and in-memory pause flags here so that
            # no orphaned DB pause_pending=1 (from any code path — a start()/
            # escalation race, a crash mid-pause, a stale row) can make
            # lifecycle.before_model reject the very first model turn. This is the
            # single choke point every run passes through, so it is the safest
            # place to guarantee the invariant "running ⇒ not pause_pending".
            control.pause_pending = False
            db.execute(
                "UPDATE workflows SET status=?,pause_pending=0,pause_reason=NULL,updated_at=? WHERE id=?",
                (WorkflowStatus.running, now(), workflow_id),
            )
            await hub.publish(workflow_id, {"type": "workflow_started", "workflow_id": workflow_id})
            while True:
                if control.stop_requested:
                    return
                await control.resume_event.wait()
                workflow = db.workflow(workflow_id)
                if not workflow:
                    return
                step = next((item for item in workflow["steps"] if item["status"] not in {StepStatus.completed, StepStatus.skipped}), None)
                if not step:
                    output_hash = "workspace-version:" + str(
                        workspace_catalog.current_version(
                            workflow_id, Path(workflow["workspace_dir"])
                        )
                    )
                    db.execute(
                        "UPDATE workflows SET status=?,current_step=NULL,updated_at=? WHERE id=?",
                        (WorkflowStatus.completed, now(), workflow_id),
                    )
                    db.execute(
                        "UPDATE workflow_runs SET status='completed',output_hash=?,completed_at=?,updated_at=? WHERE id=?",
                        (output_hash, now(), now(), workflow_run_id),
                    )
                    db.add_log(workflow_id, None, "info", "工作流全部完成")
                    await hub.publish(workflow_id, {"type": "workflow_completed", "workflow_id": workflow_id})
                    return
                if step["status"] == StepStatus.waiting_checkpoint:
                    await self._wait_checkpoint(workflow_id, step, control)
                    continue
                await self._execute_step(workflow, step, workflow_run_id)
                workflow_state = db.one(
                    "SELECT status FROM workflows WHERE id=?", (workflow_id,)
                )
                if workflow_state and workflow_state.get("status") == WorkflowStatus.paused:
                    return
                current = db.one("SELECT status FROM workflow_steps WHERE id=?", (step["id"],))
                if not current or current["status"] in {StepStatus.failed, StepStatus.stalled}:
                    return
                if current["status"] == StepStatus.waiting_checkpoint:
                    continue
                # A step left pending after execution is the autonomous compile-repair
                # signal: _execute_step reset writer+compile to pending and armed a
                # repair revision. Re-loop so the driver re-runs the writer (then
                # compile) instead of marking this step complete.
                if current["status"] == StepStatus.pending:
                    continue
                # Suppress the writer's approval checkpoint while an autonomous
                # compile-repair is in flight. The human already approved this
                # writer once; re-running it to fix compiler findings must not pause
                # for a fresh approval or the loop could never close on its own.
                repair_active = self._compile_repair_pending_for(
                    workflow_id, str(step["skill_name"])
                )
                if workflow["enable_checkpoints"] and step["has_checkpoint"] and not repair_active:
                    await self._create_checkpoint(workflow_id, step)
                else:
                    self._complete_step(step["id"])
        except asyncio.CancelledError:
            return
        except Exception as exc:
            db.execute(
                "UPDATE workflow_runs SET status='failed',error_message=?,completed_at=?,updated_at=? WHERE id=?",
                (str(exc), now(), now(), workflow_run_id),
            )
            db.execute("UPDATE workflows SET status=?,updated_at=? WHERE id=?", (WorkflowStatus.failed, now(), workflow_id))
            db.add_log(workflow_id, None, "error", f"工作流异常：{exc}")
            await hub.publish(workflow_id, {"type": "workflow_failed", "workflow_id": workflow_id, "error": str(exc)})

    async def _execute_step(
        self, workflow: dict[str, Any], step: dict[str, Any], workflow_run_id: str
    ) -> None:
        await self._execute_step_v3(workflow, step, workflow_run_id)

    async def _execute_step_v3(
        self, workflow: dict[str, Any], step: dict[str, Any], workflow_run_id: str
    ) -> None:
        workflow_id = str(workflow["id"])
        workspace = Path(workflow["workspace_dir"])
        policy = policy_for_step(str(step["skill_name"]), step["output_files"])
        db.execute(
            "UPDATE workflow_steps SET status=?,started_at=?,completed_at=NULL,error_message=NULL WHERE id=?",
            (StepStatus.running, now(), step["id"]),
        )
        db.execute(
            "UPDATE workflows SET status=?,current_step=?,updated_at=? WHERE id=?",
            (WorkflowStatus.running, step["skill_name"], now(), workflow_id),
        )
        db.add_log(workflow_id, step["skill_name"], "progress", f"Started: {step['display_name']}")
        await hub.publish(
            workflow_id,
            {"type": "step_started", "workflow_id": workflow_id, "step": step["skill_name"]},
        )

        retries = max(1, min(3, int(workflow["params"].get("step_retry_limit", 2))))
        last_error: Exception | None = None
        resumable = self._latest_resumable_step_run(
            workflow_id, str(step["skill_name"]), workspace
        )
        if resumable:
            step_run_id = str(resumable["id"])
            workflow_run_id = str(resumable["workflow_run_id"])
            overlay_dir = Path(str(resumable["overlay_dir"]))
            resume_view: Path | None = overlay_dir / "view"
            db.execute(
                "UPDATE step_runs SET status='running',completed_at=NULL,error_message=NULL,"
                "lease_generation=lease_generation+1,resume_count=resume_count+1,updated_at=? "
                "WHERE id=?",
                (now(), step_run_id),
            )
        else:
            step_run_id = f"srun_{uuid.uuid4().hex}"
            overlay_dir = workspace / ".mas" / "overlays" / step_run_id
            resume_view = None
            db.create_step_run(
                workflow_run_id,
                str(step["skill_name"]),
                step_run_id=step_run_id,
                workflow_step_id=int(step["id"]),
                status="running",
                input_hash=workspace_catalog.input_version_key(
                    workflow_id, workspace, policy
                ),
                overlay_dir=str(overlay_dir),
                resume_cursor={"attempt": 1},
            )
            db.execute(
                "UPDATE step_runs SET started_at=?,updated_at=? WHERE id=?",
                (now(), now(), step_run_id),
            )
        db.execute(
            "UPDATE step_runs SET overlay_id=?,pause_pending=0,pending_action=?,"
            "last_productive_activity_at=?,updated_at=? WHERE id=?",
            (
                step_run_id,
                "resume_sdk_session" if resumable else "start_sdk_session",
                now(),
                now(),
                step_run_id,
            ),
        )
        for attempt in range(1, retries + 1):
            attempt_row = db.one(
                "SELECT COALESCE(MAX(attempt_no),0)+1 AS attempt_no FROM step_attempts "
                "WHERE step_run_id=?",
                (step_run_id,),
            ) or {"attempt_no": 1}
            attempt_no = int(attempt_row["attempt_no"])
            attempt_id = f"sattempt_{uuid.uuid4().hex}"
            db.execute(
                "INSERT INTO step_attempts("
                "id,workflow_id,step_run_id,attempt_no,lease_generation,trigger,status,started_at"
                ") SELECT ?,workflow_id,id,?,lease_generation,?,'running',? FROM step_runs WHERE id=?",
                (
                    attempt_id,
                    attempt_no,
                    "resume" if resumable and attempt == 1 else ("retry" if attempt > 1 else "start"),
                    now(),
                    step_run_id,
                ),
            )
            db.execute(
                "UPDATE workflow_runs SET resume_cursor=?,updated_at=? WHERE id=?",
                (
                    json.dumps(
                        {
                            "step": step["skill_name"],
                            "step_run_id": step_run_id,
                            "attempt": attempt_no,
                        },
                        ensure_ascii=False,
                    ),
                    now(),
                    workflow_run_id,
                ),
            )
            revision = db.one(
                "SELECT * FROM step_revisions WHERE workflow_id=? AND step_name=? "
                "AND status IN ('pending','running') ORDER BY revision_no DESC LIMIT 1",
                (workflow_id, step["skill_name"]),
            )
            if revision:
                db.execute(
                    "UPDATE step_revisions SET status='running',run_id=? WHERE id=?",
                    (step_run_id, revision["id"]),
                )

            overlay = StepOverlay(workspace, step_run_id, policy, workflow_id)
            owner_token = bind_process_owner(
                ProcessOwner(
                    workflow_id=workflow_id,
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                    step_name=str(step["skill_name"]),
                )
            )
            active_gate = "candidate_generation"
            try:
                view = await asyncio.to_thread(overlay.prepare, resume_view)
                if resume_view is not None:
                    db.add_log(
                        workflow_id,
                        step["skill_name"],
                        "progress",
                        "已恢复上次暂停时保留的步骤草稿",
                    )
                run_workflow = dict(workflow)
                run_workflow["workspace_dir"] = str(view)
                run_step = dict(step)
                run_step["run_id"] = step_run_id
                run_step["workflow_run_id"] = workflow_run_id
                from .policy import SYSTEM_POLICIES

                if self.runner:
                    await self.runner(run_workflow, run_step)
                elif run_step["skill_name"] in SYSTEM_POLICIES:
                    from .deterministic import run_deterministic

                    # compile/docx steps fail almost exclusively on
                    # agent-authored CONTENT (LaTeX errors, unresolved
                    # \includegraphics targets, layout-quota violations,
                    # low-resolution images). Under candidate_generation those
                    # are treated as infrastructure faults, so two attempts end
                    # the WHOLE workflow instead of pausing for a revision the
                    # writer could make. Use a business gate so delivery
                    # failures park for repair like every other content gate.
                    active_gate = "deterministic_delivery"
                    if not await run_deterministic(run_workflow, run_step):
                        raise RuntimeError(
                            f"No deterministic executor for {run_step['skill_name']}"
                        )
                    # The compiler accepted the document: close any open autonomous
                    # compile-repair revision on this compile step's writer so the
                    # loop ends and the writer's approval checkpoint is no longer
                    # suppressed on future runs.
                    _closed_writer = self._writer_skill_for_compile(
                        workflow, str(run_step["skill_name"])
                    )
                    if _closed_writer is not None:
                        db.execute(
                            "UPDATE step_revisions SET status='applied',applied_at=? "
                            "WHERE workflow_id=? AND step_name=? AND action=? "
                            "AND status IN ('pending','running')",
                            (now(), workflow_id, _closed_writer, AUTO_COMPILE_REPAIR_ACTION),
                        )
                else:
                    from .sdk_runtime import run_sdk_skill

                    await run_sdk_skill(run_workflow, run_step)
                    if (
                        run_step["skill_name"] == "auto-paper-improvement-loop"
                        and (view / "paper" / "main.tex").is_file()
                    ):
                        # The repair Agent owns paper sources only. The core
                        # deterministically refreshes PDF/compile evidence so an
                        # older PDF cannot satisfy a repaired paper candidate.
                        from .deterministic import compile_latex

                        params = workflow.get("params") or {}
                        # Same reasoning as above: a repair that breaks LaTeX is
                        # a content problem to fix, not a reason to kill the run.
                        active_gate = "deterministic_delivery"
                        await compile_latex(
                            view,
                            english=str(params.get("language") or "zh") == "en",
                            max_pages=int(params.get("max_pages") or 0) or None,
                            quota_params=params,
                        )
                        db.add_log(
                            workflow_id, step["skill_name"], "progress",
                            "论文改进源文件已由确定性编译器重新生成 PDF 和编译报告",
                        )

                await self.safe_point(workflow_id, step_run_id, "candidate_generated")

                _record_step_gate(
                    workflow_id,
                    str(step["skill_name"]),
                    active_gate,
                    "passed",
                    "Agent/runner returned a candidate draft for deterministic validation",
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                )

                # A retained draft may already contain reports written by the deterministic
                # validators. They are trusted only while byte-identical to the retained safe
                # point; the Agent still cannot create or modify these reserved paths.
                active_gate = "stage_permissions"
                overlay.validate_policy(
                    {*_system_artifacts_for_step(str(step["skill_name"])),
                     f".quality/{step['skill_name']}.json"}
                )
                _record_step_gate(
                    workflow_id,
                    str(step["skill_name"]),
                    active_gate,
                    "passed",
                    "No write or delete escaped the stage policy",
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                )
                active_gate = "required_outputs"
                self._validate_outputs(view, run_step, policy.required_outputs)
                _record_step_gate(
                    workflow_id,
                    str(step["skill_name"]),
                    active_gate,
                    "passed",
                    "All declared and policy-required outputs are present and non-empty",
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                )
                active_gate = "stage_contract"
                contract_issues = self._validate_stage_contract(view, run_step)
                if contract_issues:
                    db.add_log(
                        workflow_id, str(step["skill_name"]), "warning",
                        "阶段契约(顾问)：" + "；".join(contract_issues[:5]),
                    )
                _record_step_gate(
                    workflow_id,
                    str(step["skill_name"]),
                    active_gate,
                    "passed",
                    "Stage handoff recorded (advisory; issues logged, not blocking)"
                    if contract_issues else "The stage handoff and ownership contract is valid",
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                )
                if run_step["skill_name"] == "comp-code":
                    active_gate = "authoritative_execution"
                    receipt = run_step.get("_authoritative_execution")
                    if receipt is None and self.runner is not None:
                        validated_receipt: dict[str, Any] = {}
                        receipt_evidence = (
                            "Injected test runner supplied the candidate; production Agent receipt "
                            "validation was not applicable"
                        )
                    else:
                        validated_receipt = _validate_authoritative_execution_receipt(
                            workflow_id,
                            step_run_id,
                            receipt,
                        )
                        receipt_evidence = (
                            "The single isolated code/main.py execution receipt is valid; "
                            f"{len(validated_receipt.get('args') or ())} argument(s) were recorded. "
                            "No second subprocess was launched"
                        )
                        db.append_event(
                            workflow_id,
                            "authoritative_execution_validated",
                            payload=validated_receipt,
                            workflow_run_id=workflow_run_id,
                            step_run_id=step_run_id,
                        )
                    _record_step_gate(
                        workflow_id,
                        str(step["skill_name"]),
                        active_gate,
                        "passed",
                        receipt_evidence,
                        workflow_run_id=workflow_run_id,
                        step_run_id=step_run_id,
                    )

                from .lifecycle import lifecycle
                from .gate_registry import gate_engine

                active_gate = "semantic_quality"
                gate_ticket = lifecycle.before_gate(
                    workflow_id, name=active_gate, step_run_id=step_run_id
                )
                try:
                    gate_execution = gate_engine.run_semantic(
                        view, workflow, run_step, step_run_id
                    )
                except Exception:
                    lifecycle.after_gate(gate_ticket, status="failed")
                    raise
                lifecycle.after_gate(
                    gate_ticket,
                    status="passed",
                    counters={"findings": len(gate_execution.findings)},
                )
                for finding in gate_execution.findings:
                    if finding.level != "error":
                        db.add_log(workflow_id, step["skill_name"], finding.level, finding.message)
                _record_step_gate(
                    workflow_id,
                    str(step["skill_name"]),
                    active_gate,
                    "passed",
                    f"No blocking finding; {len(gate_execution.findings)} finding(s) recorded"
                    + ("; cached deterministic result reused" if gate_execution.reused else ""),
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                )
                await self.safe_point(workflow_id, step_run_id, "semantic_quality")

                from .sdk_runtime import run_post_gate_subagents

                active_gate = "sdk_post_gate_review"
                # When the writer re-runs purely to fix a COMPILE failure (an open
                # autonomous compile-repair revision), skip the post-gate review
                # subagents entirely. The compiler itself is the objective judge of
                # a compile-repair round; re-running the scientific/citation/layout
                # reviewers here only burns tokens on content the human already
                # approved and that has not changed for a content reason. The
                # reviewers still run on the writer's FIRST (content) pass.
                _skip_review_for_compile_repair = self._compile_repair_pending_for(
                    workflow_id, str(step["skill_name"])
                )
                review = (
                    {"ran": False, "repaired": False, "issue_count": 0}
                    if self.runner is not None or _skip_review_for_compile_repair
                    else await run_post_gate_subagents(run_workflow, run_step)
                )
                if _skip_review_for_compile_repair:
                    db.add_log(
                        workflow_id,
                        str(step["skill_name"]),
                        "info",
                        "编译修复重跑：跳过审阅子智能体（仅精确修复编译错误，不重复内容审查）。",
                    )
                # Bounded, autonomous fix-or-rebut loop. Post-gate reviewers are
                # advisory: the implementer either fixes an evidence-supported
                # finding or rebuts a false positive, and the run PROCEEDS on its
                # own after a bounded number of rounds — it never parks on a human
                # for a reviewer disagreement. Deterministic gates below still
                # block. Residual findings are journaled as acknowledged.
                review_fingerprints: set[str] = set()
                repair_round = 0
                converged = True
                # The reviewer fix-or-rebut budget is now the user's
                # improvement_rounds (was a hardcoded 3 / dead param). Fast mode
                # halves it (min 1) so a low-cost run does fewer polish rounds.
                _params = workflow.get("params") or {}
                _rounds = int(_params.get("improvement_rounds", MAX_POST_GATE_REPAIR_ROUNDS) or MAX_POST_GATE_REPAIR_ROUNDS)
                if str(_params.get("validation_mode", "strict")).lower() == "fast":
                    _rounds = max(1, _rounds // 2)
                repair_budget = max(1, _rounds)
                while review["repaired"]:
                    fingerprint = str(review.get("issue_fingerprint") or "")
                    repeated = bool(fingerprint) and fingerprint in review_fingerprints
                    # Stop iterating (fail-open) when the SAME findings survived a
                    # round in which the implementer changed nothing (a standing
                    # rebuttal), or when the round budget is spent. Either way the
                    # pipeline continues rather than stalling.
                    if (repeated and not review.get("fixed")) or repair_round >= repair_budget:
                        converged = False
                        break
                    if fingerprint:
                        review_fingerprints.add(fingerprint)
                    repair_round += 1
                    # A repair round that edited artifacts must re-pass every
                    # deterministic gate; a pure rebuttal re-validates the
                    # unchanged, already-valid candidate.
                    overlay.validate_policy(
                        {*_system_artifacts_for_step(str(step["skill_name"])),
                         f".quality/{step['skill_name']}.json"}
                    )
                    self._validate_outputs(view, run_step, policy.required_outputs)
                    self._validate_stage_contract(view, run_step)
                    if run_step["skill_name"] == "comp-code":
                        validated_receipt = _validate_authoritative_execution_receipt(
                            workflow_id, step_run_id, run_step.get("_authoritative_execution")
                        )
                        db.append_event(
                            workflow_id, "authoritative_execution_validated",
                            payload=validated_receipt, workflow_run_id=workflow_run_id,
                            step_run_id=step_run_id,
                        )
                    gate_execution = gate_engine.run_semantic(
                        view, workflow, run_step, step_run_id
                    )
                    await self.safe_point(workflow_id, step_run_id, "post_review_repair_validated")
                    review = await run_post_gate_subagents(run_workflow, run_step)
                if not converged and review.get("fixed"):
                    # The loop breaks AFTER run_post_gate_subagents has already run
                    # its repair turn, so on the round-budget arm the final repair's
                    # mutations would reach overlay.commit having passed no
                    # deterministic gate — the recorded semantic_quality result would
                    # describe an older artifact state, and for comp-code a repair
                    # that edited code/ without re-running main.py would commit
                    # against a stale execution receipt. Re-validate once (no further
                    # reviewer round) so what we commit is always what we checked.
                    overlay.validate_policy(
                        {*_system_artifacts_for_step(str(step["skill_name"])),
                         f".quality/{step['skill_name']}.json"}
                    )
                    self._validate_outputs(view, run_step, policy.required_outputs)
                    self._validate_stage_contract(view, run_step)
                    if run_step["skill_name"] == "comp-code":
                        validated_receipt = _validate_authoritative_execution_receipt(
                            workflow_id, step_run_id, run_step.get("_authoritative_execution")
                        )
                        db.append_event(
                            workflow_id, "authoritative_execution_validated",
                            payload=validated_receipt, workflow_run_id=workflow_run_id,
                            step_run_id=step_run_id,
                        )
                    gate_execution = gate_engine.run_semantic(
                        view, workflow, run_step, step_run_id
                    )
                if review["ran"] and converged:
                    _record_step_gate(
                        workflow_id,
                        str(step["skill_name"]),
                        active_gate,
                        "passed",
                        "All declared post-gate SDK reviewers completed without unresolved P0/P1 findings",
                        workflow_run_id=workflow_run_id,
                        step_run_id=step_run_id,
                    )
                elif review["ran"] and not converged:
                    # Fail-open: reviewers did not converge within the round
                    # budget. Journal the residual findings as acknowledged
                    # (they remain visible as open quality_issues in the panel)
                    # and proceed autonomously. This is deliberate: a reviewer
                    # false positive must not be able to halt the workflow.
                    residual = review.get("blocking") or []
                    for issue in residual:
                        if isinstance(issue, dict):
                            db.add_log(
                                workflow_id, str(step["skill_name"]), "warning",
                                "审查未收敛·已记录不阻断："
                                f"[{issue.get('severity', 'P?')}] {issue.get('category', '')} "
                                f"{issue.get('file_path', '') or ''} — {str(issue.get('evidence', ''))[:160]}",
                            )
                    _record_step_gate(
                        workflow_id,
                        str(step["skill_name"]),
                        active_gate,
                        "passed",
                        f"审查在 {repair_budget} 轮修复/反驳内未完全收敛；"
                        f"残留 {len(residual)} 条建议已记录为可追踪问题，工作流自主继续"
                        "（确定性门禁已全部通过）",
                        workflow_run_id=workflow_run_id,
                        step_run_id=step_run_id,
                    )

                resolution: dict[str, Any] | None = None
                if revision and revision.get("action") == AUTO_COMPILE_REPAIR_ACTION:
                    # An autonomous compile-repair revision is verified by the
                    # compiler itself on the next compile pass, not by per-item
                    # written evidence. It intentionally stays open (resolution
                    # left None) until compile accepts the document, which is the
                    # durable "repair in progress" signal across restarts.
                    active_gate = "feedback"
                    _record_step_gate(
                        workflow_id,
                        str(step["skill_name"]),
                        active_gate,
                        "passed",
                        "Autonomous compile-repair revision; verified by the compiler on re-compile",
                        workflow_run_id=workflow_run_id,
                        step_run_id=step_run_id,
                    )
                elif revision:
                    active_gate = "feedback"
                    # Advisory (2026-07-27 redesign): try to validate the revision
                    # evidence, but a missing/incomplete evidence JSON logs and
                    # proceeds instead of blocking. The agent already re-ran against
                    # the feedback; we do not pause an unattended run on the shape
                    # of its evidence file.
                    try:
                        resolution = self._validate_revision_resolution(view, revision)
                        evidence = "Every feedback item is satisfied with explicit evidence"
                    except Exception as exc:
                        resolution = None
                        evidence = f"Revision evidence advisory (logged, not blocking): {exc}"
                        db.add_log(
                            workflow_id, str(step["skill_name"]), "warning",
                            "反馈门(顾问)：" + str(exc),
                        )
                    _record_step_gate(
                        workflow_id,
                        str(step["skill_name"]),
                        active_gate,
                        "passed",
                        evidence,
                        workflow_run_id=workflow_run_id,
                        step_run_id=step_run_id,
                    )

                system_paths = _system_artifacts_for_step(str(step["skill_name"]))
                system_paths.add(f".quality/{step['skill_name']}.json")
                active_gate = "atomic_commit"
                await self.safe_point(workflow_id, step_run_id, "before_commit")
                commit_ticket = lifecycle.before_commit(
                    workflow_id, name=active_gate, step_run_id=step_run_id
                )
                try:
                    commit = await asyncio.to_thread(
                        overlay.commit,
                        workflow_id,
                        workflow_run_id,
                        system_paths,
                    )
                except Exception:
                    lifecycle.after_commit(commit_ticket, status="failed")
                    raise
                lifecycle.after_commit(
                    commit_ticket,
                    status="completed",
                    counters={"changed_paths": len(commit.changed_paths)},
                    evidence={"output_hash": commit.output_hash},
                )
                db.execute(
                    "UPDATE step_runs SET status='completed',output_hash=?,completed_at=?,updated_at=? WHERE id=?",
                    (commit.output_hash, now(), now(), step_run_id),
                )
                db.execute(
                    "UPDATE step_attempts SET status='completed',completed_at=? WHERE id=?",
                    (now(), attempt_id),
                )
                db.execute(
                    "UPDATE step_runs SET pending_action=NULL,pause_pending=0,updated_at=? "
                    "WHERE id=?",
                    (now(), step_run_id),
                )
                db.append_event(
                    workflow_id,
                    "step_run_committed",
                    payload={
                        "step": step["skill_name"],
                        "attempt": attempt_no,
                        "changed_paths": list(commit.changed_paths),
                        "artifact_ids": list(commit.artifact_ids),
                    },
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                )
                _record_step_gate(
                    workflow_id,
                    str(step["skill_name"]),
                    active_gate,
                    "passed",
                    f"Committed {len(commit.changed_paths)} changed path(s) as one recoverable transaction",
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                )
                if revision and resolution is not None:
                    self._apply_revision_resolution(revision, resolution)
                if resume_view is not None and resume_view.parent != overlay.overlay_parent:
                    shutil.rmtree(resume_view.parent, ignore_errors=True)
                last_error = None
                break
            except CitationVerificationRequired as exc:
                db.execute(
                    "UPDATE step_runs SET status='waiting_checkpoint',error_message=?,updated_at=? WHERE id=?",
                    (str(exc), now(), step_run_id),
                )
                db.execute(
                    "UPDATE step_attempts SET status='waiting_checkpoint',error_class=?,"
                    "error_message=?,completed_at=? WHERE id=?",
                    (type(exc).__name__, str(exc), now(), attempt_id),
                )
                await self._create_citation_checkpoint(workflow_id, step, exc)
                return
            except asyncio.CancelledError:
                db.execute(
                    "UPDATE step_runs SET status='interrupted',error_message=?,completed_at=?,updated_at=? WHERE id=?",
                    ("Execution paused before commit; draft preserved", now(), now(), step_run_id),
                )
                db.execute(
                    "UPDATE step_attempts SET status='interrupted',error_class='cancelled',"
                    "error_message=?,completed_at=? WHERE id=?",
                    ("Application stopped before the next safe point", now(), attempt_id),
                )
                db.add_log(
                    workflow_id,
                    step["skill_name"],
                    "info",
                    "步骤已暂停，未提交产物已保留；继续运行时将从草稿恢复",
                )
                db.execute(
                    "UPDATE workflow_steps SET status=?,started_at=NULL,error_message=NULL "
                    "WHERE id=? AND status=?",
                    (StepStatus.pending, step["id"], StepStatus.running),
                )
                if revision:
                    db.execute(
                        "UPDATE step_revisions SET status='pending' WHERE id=?",
                        (revision["id"],),
                    )
                raise
            except WorkflowStalledError as exc:
                timestamp = now()
                db.execute(
                    "UPDATE step_runs SET status='stalled',error_message=?,pending_action=?,"
                    "completed_at=NULL,updated_at=? WHERE id=?",
                    (
                        str(exc),
                        json.dumps({"action": "continue_or_revise", "reason": str(exc)}, ensure_ascii=False),
                        timestamp,
                        step_run_id,
                    ),
                )
                db.execute(
                    "UPDATE step_attempts SET status='stalled',error_class=?,error_message=?,"
                    "completed_at=? WHERE id=?",
                    (type(exc).__name__, str(exc), timestamp, attempt_id),
                )
                db.execute(
                    "UPDATE workflow_steps SET status=?,error_message=?,completed_at=NULL WHERE id=?",
                    (StepStatus.stalled, str(exc), step["id"]),
                )
                db.execute(
                    "UPDATE workflows SET status=?,pause_pending=0,pause_reason=?,updated_at=? WHERE id=?",
                    (WorkflowStatus.stalled, "agent_stalled", timestamp, workflow_id),
                )
                db.execute(
                    "UPDATE workflow_runs SET status='stalled',error_message=?,updated_at=? WHERE id=?",
                    (str(exc), timestamp, workflow_run_id),
                )
                db.add_log(workflow_id, step["skill_name"], "warning", str(exc))
                await hub.publish(
                    workflow_id,
                    {"type": "workflow_stalled", "step": step["skill_name"], "reason": str(exc)},
                )
                return
            except WorkflowPausePendingError as exc:
                # A USER pause landed on a lifecycle boundary (before_model/tool/
                # commit) mid-step. This is NOT a gate/quality failure: it must NOT
                # fall through to the generic handler below, which would log
                # "Attempt N failed a policy or quality gate; retrying", re-enter
                # the turn (immediately re-hitting the pending flag), burn the retry
                # budget, and then FAIL the whole workflow on a benign pause — the
                # exact 2026-07-27 "Workflow pause is pending before model" incident.
                # Instead park cleanly + resumably in a single pass, mirroring the
                # escalation path (_escalate_pause): workflow→paused, step_run→
                # paused (kept resumable via overlay + resume_sdk_session), attempt→
                # interrupted. The driver returns at the status==paused check and
                # Resume re-runs exactly this interrupted unit from the journal.
                timestamp = now()
                db.execute(
                    "UPDATE step_runs SET status='paused',pause_pending=0,"
                    "last_safe_point=?,pending_action=COALESCE(pending_action,'resume_sdk_session'),"
                    "completed_at=NULL,updated_at=? WHERE id=?",
                    (f"user_pause:before_{exc.kind}", timestamp, step_run_id),
                )
                db.execute(
                    "UPDATE step_attempts SET status='interrupted',error_class=?,"
                    "error_message=?,completed_at=? WHERE id=?",
                    (type(exc).__name__, str(exc), timestamp, attempt_id),
                )
                db.execute(
                    "UPDATE workflows SET status=?,pause_pending=0,"
                    "last_activity_at=?,updated_at=? WHERE id=?",
                    (WorkflowStatus.paused, timestamp, timestamp, workflow_id),
                )
                db.execute(
                    "UPDATE workflow_runs SET status='paused',updated_at=? WHERE id=?",
                    (timestamp, workflow_run_id),
                )
                if revision:
                    db.execute(
                        "UPDATE step_revisions SET status='pending' WHERE id=?",
                        (revision["id"],),
                    )
                db.add_log(
                    workflow_id,
                    step["skill_name"],
                    "info",
                    "工作流已按用户请求暂停（当前步骤已保留，可无缝继续）",
                )
                await hub.publish(
                    workflow_id,
                    {
                        "type": "workflow_paused",
                        "workflow_id": workflow_id,
                        "step": step["skill_name"],
                        "safe_point": f"user_pause:before_{exc.kind}",
                    },
                )
                return
            except Exception as exc:
                _record_step_gate(
                    workflow_id,
                    str(step["skill_name"]),
                    active_gate,
                    "failed",
                    str(exc),
                    workflow_run_id=workflow_run_id,
                    step_run_id=step_run_id,
                )
                last_error = exc
                resume_view = overlay.root if overlay.root.is_dir() else resume_view
                db.execute(
                    "UPDATE step_runs SET pending_action=?,updated_at=? WHERE id=?",
                    (
                        json.dumps(
                            {"gate": active_gate, "error": str(exc)},
                            ensure_ascii=False,
                        ),
                        now(),
                        step_run_id,
                    ),
                )
                db.execute(
                    "UPDATE step_runs SET status=?,error_message=?,completed_at=?,updated_at=? WHERE id=?",
                    (
                        "running" if attempt < retries else "failed",
                        str(exc),
                        None if attempt < retries else now(),
                        now(),
                        step_run_id,
                    ),
                )
                db.execute(
                    "UPDATE step_attempts SET status='failed',error_class=?,error_message=?,"
                    "completed_at=? WHERE id=?",
                    (type(exc).__name__, str(exc), now(), attempt_id),
                )
                if revision:
                    db.execute(
                        "UPDATE step_revisions SET status='pending' WHERE id=?",
                        (revision["id"],),
                    )
                if attempt < retries:
                    db.add_log(
                        workflow_id,
                        step["skill_name"],
                        "warning",
                        f"Attempt {attempt} failed a policy or quality gate; retrying: {exc}",
                    )
                    await hub.publish(
                        workflow_id,
                        {
                            "type": "step_retry",
                            "step": step["skill_name"],
                            "attempt": attempt + 1,
                            "error": str(exc),
                        },
                    )
            finally:
                reset_process_owner(owner_token)

        if last_error is None:
            return

        # ---- Round cap → downgrade-proceed (2026-07-27 redesign) ----------------
        # Each business-hold / compile-repair round re-runs _execute_step, so the
        # count of step_runs for this step IS the round number. Once the agent (or
        # the writer, for compile) has had gate_repair_rounds attempts and still
        # trips a BUSINESS/QUALITY gate, we do not loop forever and we do not park
        # on a human: we commit the best candidate we have and proceed. This is the
        # safety valve behind "run 100 problems to completion, zero intervention".
        # Infra faults (candidate_generation SDK death, atomic_commit, post-gate
        # transport) are NOT in _GATE_REPAIR_GATES and still fall through to the
        # loud-fail path so real software defects are never silently downgraded.
        cap_params = workflow.get("params") or {}
        gate_repair_rounds = max(
            1, int(cap_params.get("gate_repair_rounds", GATE_REPAIR_ROUNDS_DEFAULT))
        )
        round_row = db.one(
            "SELECT COUNT(*) AS n FROM step_runs WHERE workflow_id=? AND step_name=?",
            (workflow_id, step["skill_name"]),
        ) or {"n": 1}
        round_no = int(round_row.get("n") or 1)
        if active_gate in _GATE_REPAIR_GATES and round_no >= gate_repair_rounds and "view" in locals():
            try:
                downgrade_system_paths = _system_artifacts_for_step(str(step["skill_name"]))
                downgrade_system_paths.add(f".quality/{step['skill_name']}.json")
                commit = await asyncio.to_thread(
                    overlay.commit, workflow_id, workflow_run_id, downgrade_system_paths
                )
                db.execute(
                    "UPDATE step_runs SET status='completed',output_hash=?,pending_action=NULL,"
                    "pause_pending=0,completed_at=?,updated_at=? WHERE id=?",
                    (commit.output_hash, now(), now(), step_run_id),
                )
            except Exception as commit_error:
                # A failed best-effort commit must not stall the run either.
                db.add_log(
                    workflow_id, str(step["skill_name"]), "warning",
                    f"降级放行时提交候选失败，仍继续：{commit_error}",
                )
                db.execute(
                    "UPDATE step_runs SET status='completed',pending_action=NULL,pause_pending=0,"
                    "completed_at=?,updated_at=? WHERE id=?",
                    (now(), now(), step_run_id),
                )
            db.execute(
                "UPDATE step_attempts SET status='completed',completed_at=? WHERE id=?",
                (now(), attempt_id),
            )
            db.add_log(
                workflow_id, str(step["skill_name"]), "warning",
                f"门禁 {active_gate} 经 {round_no} 轮自动修复仍未通过；按'循环N轮后降级放行'策略"
                f"提交当前最佳候选并继续（残留问题已记录）：{str(last_error)[:200]}",
            )
            await hub.publish(
                workflow_id,
                {
                    "type": "gate_downgrade_proceed",
                    "step": step["skill_name"],
                    "gate": active_gate,
                    "round": round_no,
                    "error": str(last_error),
                },
            )
            _record_step_gate(
                workflow_id, str(step["skill_name"]), active_gate, "passed",
                f"降级放行：{round_no} 轮自动修复未收敛，按策略提交并继续",
                workflow_run_id=workflow_run_id, step_run_id=step_run_id,
            )
            return
        # -------------------------------------------------------------------------

        # Autonomous compile-repair: a compiled paper rejected by the delivery gate
        # for a content reason is handed straight back to the paper writer's own
        # root agent instead of parking on a human. writer -> compile then re-loops
        # until the compiler accepts the document. Only the delivery gate qualifies
        # (other gates on a compile step are genuine infrastructure faults), the
        # feature is on by default and can be disabled with autonomous_compile_repair,
        # and a writer sibling must exist to receive the findings.
        params = workflow.get("params") or {}
        autonomous_repair = bool(params.get("autonomous_compile_repair", True))
        writer_skill = self._writer_skill_for_compile(workflow, str(step["skill_name"]))
        if (
            active_gate == "deterministic_delivery"
            and autonomous_repair
            and writer_skill is not None
            and "view" in locals()
        ):
            await self._trigger_compile_repair(
                workflow,
                workflow_id,
                writer_skill,
                step,
                view,
                str(last_error),
            )
            return
        # Exhausted deterministic business gates require user/Agent revision,
        # not a terminally failed workflow. Infrastructure paths such as SDK
        # generation, reviewer transport and atomic commit still fail loudly
        # so software defects cannot be mislabeled as content problems.
        business_gates = {
            "deterministic_delivery",
            "stage_permissions",
            "required_outputs",
            "stage_contract",
            "authoritative_execution",
            "semantic_quality",
            "feedback",
        }
        if active_gate in business_gates:
            timestamp = now()
            db.execute(
                "UPDATE step_runs SET status='paused',error_message=?,pending_action=?,"
                "completed_at=NULL,updated_at=? WHERE id=?",
                (
                    str(last_error),
                    json.dumps(
                        {
                            "action": "revise_business_issue",
                            "gate": active_gate,
                            "error": str(last_error),
                        },
                        ensure_ascii=False,
                    ),
                    timestamp,
                    step_run_id,
                ),
            )
            db.execute(
                "UPDATE workflow_steps SET status=?,error_message=?,completed_at=NULL WHERE id=?",
                # Public workflow-step schema has no paused value; the
                # resumable pause state lives on StepRun/Workflow. Keep the
                # visible step pending with its actionable error preserved.
                (StepStatus.pending, str(last_error), step["id"]),
            )
            db.execute(
                "UPDATE workflows SET status=?,pause_pending=0,pause_reason=?,updated_at=? WHERE id=?",
                (WorkflowStatus.paused, f"business_gate:{active_gate}", timestamp, workflow_id),
            )
            db.execute(
                "UPDATE workflow_runs SET status='paused',error_message=?,updated_at=? WHERE id=?",
                (str(last_error), timestamp, workflow_run_id),
            )
            db.add_log(
                workflow_id,
                step["skill_name"],
                "warning",
                f"Business validation requires revision at {active_gate}: {last_error}",
            )
            await hub.publish(
                workflow_id,
                {
                    "type": "workflow_business_hold",
                    "step": step["skill_name"],
                    "gate": active_gate,
                    "error": str(last_error),
                },
            )
            return
        revision = db.one(
            "SELECT id FROM step_revisions WHERE workflow_id=? AND step_name=? "
            "AND status IN ('pending','running') ORDER BY revision_no DESC LIMIT 1",
            (workflow_id, step["skill_name"]),
        )
        if revision:
            db.apply_step_revision(
                revision["id"], status="failed", resolution={"error": str(last_error)}
            )
        db.execute(
            "UPDATE workflow_steps SET status=?,error_message=?,completed_at=? WHERE id=?",
            (StepStatus.failed, str(last_error), now(), step["id"]),
        )
        db.execute(
            "UPDATE workflows SET status=?,updated_at=? WHERE id=?",
            (WorkflowStatus.failed, now(), workflow_id),
        )
        db.add_log(workflow_id, step["skill_name"], "error", str(last_error))
        await hub.publish(
            workflow_id,
            {"type": "step_failed", "step": step["skill_name"], "error": str(last_error)},
        )
        raise last_error

    @staticmethod
    def _latest_resumable_step_run(
        workflow_id: str, step_name: str, workspace: Path
    ) -> dict[str, Any] | None:
        row = db.one(
            "SELECT * FROM step_runs WHERE workflow_id=? AND step_name=? "
            "AND status IN ('interrupted','paused','stalled') AND overlay_dir IS NOT NULL "
            "ORDER BY created_at DESC LIMIT 1",
            (workflow_id, step_name),
        )
        if not row or not row.get("overlay_dir"):
            return None
        view = (Path(str(row["overlay_dir"])) / "view").resolve()
        overlay_root = (workspace / ".mas" / "overlays").resolve()
        try:
            view.relative_to(overlay_root)
        except ValueError:
            return None
        return row if view.is_dir() else None

    @staticmethod
    def _validate_stage_contract(workspace: Path, step: dict[str, Any]) -> list[str]:
        """Advisory (2026-07-27 redesign): collect handoff issues, never raise.

        Returns a list of human-readable issues (empty = clean). The caller logs
        them but does not block — a missing/thin modeling handoff is something the
        modeling agent can improve, and the downstream comp-code step reads the
        handoff defensively, so this must not pause an unattended run.
        """
        issues: list[str] = []
        if step["skill_name"] != "comp-modeling":
            return issues
        handoff_path = workspace / ".mas" / "handoffs" / "modeling.json"
        try:
            handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ["Modeling StageHandoff is missing or invalid JSON"]
        required = {
            "schema_version", "subproblems", "sets", "variables", "units",
            "objectives", "constraints", "data_contract", "algorithm",
            "required_validation",
        }
        missing = sorted(required.difference(handoff))
        if missing:
            issues.append("Modeling StageHandoff misses fields: " + ", ".join(missing))
        algorithm = handoff.get("algorithm")
        stopping = algorithm.get("stopping_conditions") if isinstance(algorithm, dict) else None
        if not stopping and isinstance(algorithm, dict):
            stopping = algorithm.get("stopping")
        if not isinstance(algorithm, dict) or not algorithm.get("pseudocode") or not stopping:
            issues.append("Modeling StageHandoff algorithm requires pseudocode and stopping criteria")
        try:
            _validate_handoff_scope(handoff)
        except Exception as exc:  # scope helper raises; capture as an advisory issue
            issues.append(str(exc))
        serialized = json.dumps(handoff, ensure_ascii=False).lower()
        if ".py\"" in serialized or "modeling/" in serialized or "modeling\\" in serialized:
            issues.append("Modeling StageHandoff cannot reference persistent modeling code")
        report_path = workspace / "MODELING_REPORT.md"
        try:
            report = report_path.read_text(encoding="utf-8", errors="strict")
        except OSError:
            return [*issues, "MODELING_REPORT.md is missing"]
        if _contains_formal_solver_code(report):
            issues.append(
                "MODELING_REPORT.md contains formal solver code; use scratch_python only for ephemeral hypothesis checks"
            )
        return issues

    @staticmethod
    def _writer_skill_for_compile(workflow: dict[str, Any], compile_skill: str) -> str | None:
        """The paper-writer step whose source a failed compile must send back for repair."""
        writer_skill = _COMPILE_TO_WRITER_SKILL.get(compile_skill)
        if not writer_skill:
            return None
        for item in workflow.get("steps", []):
            if item.get("skill_name") == writer_skill:
                return writer_skill
        return None

    @staticmethod
    def _compile_repair_pending_for(workflow_id: str, writer_skill: str) -> bool:
        """True while an autonomous compile-repair revision is open for this writer."""
        row = db.one(
            "SELECT 1 FROM step_revisions WHERE workflow_id=? AND step_name=? "
            "AND action=? AND status IN ('pending','running') LIMIT 1",
            (workflow_id, writer_skill, AUTO_COMPILE_REPAIR_ACTION),
        )
        return bool(row)

    @staticmethod
    def _compile_findings_text(view: Path, fallback: str) -> str:
        """Prefer the structured compiler findings; fall back to the raw error."""
        report = view / "paper" / "COMPILE_REPORT.md"
        try:
            text = report.read_text(encoding="utf-8")
        except OSError:
            return fallback
        # Keep the human-readable findings, drop the boilerplate font-audit table.
        lines = [
            line.rstrip()
            for line in text.splitlines()
            if line.strip().startswith("- ") or line.strip().startswith("第")
        ]
        findings = "\n".join(lines).strip()
        return findings or fallback

    async def _trigger_compile_repair(
        self,
        workflow: dict[str, Any],
        workflow_id: str,
        writer_skill: str,
        compile_step: dict[str, Any],
        view: Path,
        error_text: str,
    ) -> None:
        """Hand compiler findings to the writer and re-arm writer -> compile.

        Does NOT pause the workflow: it supersedes any prior open repair revision,
        opens a fresh one carrying the exact findings, resets the writer and compile
        steps to ``pending`` so the driver re-runs them, and returns. The loop ends
        only when compile accepts the document (see the deterministic-success path).
        """
        findings = self._compile_findings_text(view, error_text)
        # Make the FULL compiler report readable by the writer. The compile step
        # failed, so it never committed — COMPILE_REPORT.md lives only in the
        # (discarded) compile overlay. The writer then runs in a FRESH overlay
        # forked from the committed base, where the file is absent, so it logged
        # "编译报告文件未落在工作区" and could only guess. Copy the report into the
        # BASE workspace (paper/ is in the writer's read_globs) so the writer's
        # next overlay inherits it and can read the exact errors, not just the
        # findings excerpt embedded in the revision feedback. Best-effort: a copy
        # failure must never break the repair loop.
        try:
            base_paper = Path(str(workflow["workspace_dir"])) / "paper"
            src_report = view / "paper" / "COMPILE_REPORT.md"
            if src_report.is_file():
                base_paper.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_report, base_paper / "COMPILE_REPORT.md")
        except OSError:
            pass
        prior = db.all(
            "SELECT id,feedback FROM step_revisions WHERE workflow_id=? AND step_name=? "
            "AND action=? AND status IN ('pending','running') ORDER BY revision_no",
            (workflow_id, writer_skill, AUTO_COMPILE_REPAIR_ACTION),
        )
        round_no = len(
            db.all(
                "SELECT id FROM step_revisions WHERE workflow_id=? AND step_name=? AND action=?",
                (workflow_id, writer_skill, AUTO_COMPILE_REPAIR_ACTION),
            )
        ) + 1
        # A repair that keeps producing the SAME findings is not making progress.
        # Per the user's directive the loop still continues (it never hard-stops on
        # its own), but the stall is surfaced loudly so a human can intervene.
        stuck = any(str(item.get("feedback") or "").strip() == findings for item in prior)
        for item in prior:
            db.execute(
                "UPDATE step_revisions SET status='superseded' WHERE id=?", (item["id"],)
            )
        revision_id = f"revision_{uuid.uuid4().hex}"
        db.execute(
            "INSERT INTO step_revisions(id,workflow_id,step_name,checkpoint_id,revision_no,action,feedback,status,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                revision_id,
                workflow_id,
                writer_skill,
                None,
                round_no,
                AUTO_COMPILE_REPAIR_ACTION,
                findings,
                "pending",
                now(),
            ),
        )
        timestamp = now()
        for skill in (writer_skill, str(compile_step["skill_name"])):
            db.execute(
                "UPDATE workflow_steps SET status=?,started_at=NULL,completed_at=NULL,error_message=NULL "
                "WHERE workflow_id=? AND skill_name=?",
                (StepStatus.pending, workflow_id, skill),
            )
        db.execute(
            "UPDATE workflows SET status=?,pause_pending=0,pause_reason=NULL,updated_at=? WHERE id=?",
            (WorkflowStatus.running, timestamp, workflow_id),
        )
        level = "warning" if stuck else "info"
        message = (
            f"编译未通过，自动将编译器意见交回论文写作根 agent 修复（第 {round_no} 轮）。"
            + ("⚠ 本轮意见与上一轮相同，可能陷入停滞，可手动暂停介入。" if stuck else "")
            + f"\n编译器意见：\n{findings[:1500]}"
        )
        db.add_log(workflow_id, writer_skill, level, message)
        await hub.publish(
            workflow_id,
            {
                "type": "compile_repair_dispatched",
                "writer_step": writer_skill,
                "compile_step": compile_step["skill_name"],
                "round": round_no,
                "stuck": stuck,
            },
        )

    @staticmethod
    def _validate_revision_resolution(
        workspace: Path, revision: dict[str, Any]
    ) -> dict[str, Any]:
        path = workspace / ".mas" / "revisions" / f"{revision['id']}.json"
        try:
            resolution = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("Revision resolution evidence is missing or invalid") from exc
        if resolution.get("revision_id") != revision["id"]:
            raise RuntimeError("Revision resolution id does not match the active feedback revision")
        expected = db.all(
            "SELECT * FROM checkpoint_feedback WHERE revision_id=? ORDER BY item_order",
            (revision["id"],),
        )
        items = resolution.get("items")
        if not isinstance(items, list) or len(items) != len(expected):
            raise RuntimeError("Not every feedback item has a structured resolution")
        for feedback, item in zip(expected, items, strict=True):
            if not isinstance(item, dict):
                raise RuntimeError("Revision resolution item must be an object")
            if str(item.get("feedback") or "").strip() != str(feedback["feedback_text"]).strip():
                raise RuntimeError("Revision resolution does not preserve the original feedback text")
            status = str(item.get("status") or "")
            evidence = item.get("evidence")
            # Agents legitimately express evidence either as a JSON array or as
            # a single delimited string ("code/main.py:175; RESULTS.md:10").
            # Both carry the same file/line references, so coerce a non-empty
            # string into a list in place rather than failing a valid revision
            # on a formatting nuance. The normalized list is what gets journaled
            # because this same resolution object flows into _apply_revision_resolution.
            if isinstance(evidence, str):
                evidence = [part.strip() for part in re.split(r"[;\n]+", evidence) if part.strip()]
                item["evidence"] = evidence
            if status not in {"satisfied", "infeasible", "unresolved"}:
                raise RuntimeError("Revision resolution has an invalid status")
            if not isinstance(evidence, list) or not any(str(value).strip() for value in evidence):
                raise RuntimeError("Every feedback item requires file, line, or execution evidence")
            if status != "satisfied":
                raise RuntimeError(f"Feedback remains {status}; the revision cannot pass automatically")
        return resolution

    @staticmethod
    def _apply_revision_resolution(
        revision: dict[str, Any], resolution: dict[str, Any]
    ) -> None:
        expected = db.all(
            "SELECT * FROM checkpoint_feedback WHERE revision_id=? ORDER BY item_order",
            (revision["id"],),
        )
        for feedback, item in zip(expected, resolution["items"], strict=True):
            db.execute(
                "UPDATE checkpoint_feedback SET status=?,reason=?,evidence=?,resolved_at=? WHERE id=?",
                (
                    item["status"],
                    str(item.get("reason") or ""),
                    json.dumps(item.get("evidence") or [], ensure_ascii=False),
                    now(),
                    feedback["id"],
                ),
            )
        db.apply_step_revision(
            revision["id"],
            status="applied",
            resolution=resolution,
        )

    async def _create_citation_checkpoint(
        self, workflow_id: str, step: dict[str, Any], error: CitationVerificationRequired
    ) -> None:
        db.execute(
            "UPDATE workflow_steps SET status=?,error_message=? WHERE id=?",
            (StepStatus.waiting_checkpoint, str(error), step["id"]),
        )
        db.execute(
            "UPDATE workflows SET status=?,updated_at=? WHERE id=?",
            (WorkflowStatus.paused, now(), workflow_id),
        )
        existing = self._pending_checkpoint(workflow_id)
        if not existing:
            db.execute(
                """INSERT INTO checkpoints(workflow_id,step_name,checkpoint_type,data,status,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (
                    workflow_id,
                    step["skill_name"],
                    "citation_verification",
                    json.dumps(
                        {
                            "unavailable": error.unavailable,
                            "citation_keys": [item["citation_key"] for item in error.records],
                        },
                        ensure_ascii=False,
                    ),
                    "pending",
                    now(),
                ),
            )
        db.add_log(workflow_id, step["skill_name"], "warning", str(error))
        await hub.publish(
            workflow_id,
            {"type": "checkpoint_pending", "step": step["skill_name"], "checkpoint_type": "citation_verification"},
        )

    def _validate_outputs(
        self, workspace: Path, step: dict[str, Any], manifest_outputs: tuple[str, ...] = ()
    ) -> None:
        missing: list[str] = []
        outputs = tuple(dict.fromkeys([*step["output_files"], *manifest_outputs]))
        for relative in outputs:
            value = str(relative)
            if any(token in value for token in ("*", "?", "[")):
                if not any(path.is_file() and path.stat().st_size > 0 for path in workspace.glob(value)):
                    missing.append(value)
                continue
            path = workspace / value.rstrip("/")
            if value.endswith("/"):
                if not path.is_dir() or not any(path.iterdir()):
                    missing.append(value)
            elif not path.is_file() or path.stat().st_size == 0:
                missing.append(value)
        if missing:
            raise RuntimeError("步骤未生成必要产物：" + ", ".join(missing))
        self._validate_companions(workspace, step)

    def _validate_companions(self, workspace: Path, step: dict[str, Any]) -> None:
        skill = step["skill_name"]
        if skill == "comp-code":
            required = ("code/main.py", "RESULTS.md", "figures/all_results.json")
            absent = [item for item in required if not (workspace / item).is_file() or (workspace / item).stat().st_size < 50]
            if absent:
                raise RuntimeError("编程步骤缺少可复现伴随产物：" + ", ".join(absent))
        if skill in {"paper-figure", "paper-figure-html", "paper-figure-drawio"}:
            manifest = workspace / "figures" / "manifest.json"
            if not manifest.is_file():
                raise RuntimeError("Figure step did not produce figures/manifest.json")
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("figures/manifest.json is not valid JSON") from exc
            records = payload.get("figures") if isinstance(payload, dict) else payload
            if not isinstance(records, list):
                raise RuntimeError("figures/manifest.json must contain a figure list")
            assets: list[str] = []
            for item in records:
                if not isinstance(item, dict):
                    continue
                names = list(item.get("files") or ())
                if item.get("editable_source"):
                    names.append(item["editable_source"])
                for name in names:
                    if not isinstance(name, str):
                        continue
                    normalized = name.replace("\\", "/").removeprefix("./")
                    candidates = [workspace / normalized]
                    if not normalized.startswith("figures/"):
                        candidates.append(workspace / "figures" / normalized)
                    if any(path.is_file() for path in candidates):
                        assets.append(normalized)
            if not assets:
                raise RuntimeError("Figure manifest contains no existing deliverable files")
            if skill == "paper-figure-drawio" and not any(item.endswith(".drawio") for item in assets):
                raise RuntimeError("Draw.io 步骤未生成可编辑的 .drawio 源文件")
            if skill == "paper-figure-html" and not any(item.endswith((".html", ".svg")) for item in assets):
                raise RuntimeError("HTML/SVG 步骤未生成可编辑的流程图源文件")

    async def _create_checkpoint(self, workflow_id: str, step: dict[str, Any]) -> None:
        db.execute(
            "UPDATE workflow_steps SET status=? WHERE id=?",
            (StepStatus.waiting_checkpoint, step["id"]),
        )
        db.execute("UPDATE workflows SET status=?,updated_at=? WHERE id=?", (WorkflowStatus.paused, now(), workflow_id))
        db.execute(
            "INSERT INTO checkpoints(workflow_id,step_name,checkpoint_type,data,status,created_at) VALUES(?,?,?,?,?,?)",
            (
                workflow_id,
                step["skill_name"],
                step["checkpoint_type"],
                json.dumps({"output_files": step["output_files"]}, ensure_ascii=False),
                "pending",
                now(),
            ),
        )
        self._finalize_step_commit(int(step["id"]))
        workflow = db.workflow(workflow_id) or {}
        timeout = max(60, int(workflow.get("params", {}).get("checkpoint_timeout_seconds", 600)))
        evidence = (
            "引用真实性问题必须人工处理，不自动批准"
            if step.get("checkpoint_type") == "citation_verification"
            else f"等待人工确认；{timeout} 秒无操作后自动批准"
        )
        _record_step_gate(
            workflow_id,
            str(step["skill_name"]),
            "human_checkpoint",
            "waiting",
            evidence,
        )
        await hub.publish(workflow_id, {"type": "checkpoint_pending", "step": step["skill_name"]})

    async def _wait_checkpoint(self, workflow_id: str, step: dict[str, Any], control: WorkflowControl) -> None:
        checkpoint = self._pending_checkpoint(workflow_id)
        if not checkpoint:
            checkpoint = db.one(
                "SELECT * FROM checkpoints WHERE workflow_id=? AND step_name=? "
                "AND status='resolved' AND applied_at IS NULL ORDER BY id DESC LIMIT 1",
                (workflow_id, step["skill_name"]),
            )
        if checkpoint and checkpoint["status"] == "pending":
            control.checkpoint_event.clear()
            workflow = db.workflow(workflow_id) or {}
            timeout = max(60, int(workflow.get("params", {}).get("checkpoint_timeout_seconds", 600)))
            if checkpoint["checkpoint_type"] == "citation_verification":
                await control.checkpoint_event.wait()
            else:
                while True:
                    try:
                        await asyncio.wait_for(control.checkpoint_event.wait(), timeout=timeout)
                        break
                    except TimeoutError:
                        # If the USER explicitly paused while the confirm window was
                        # counting down, honor the pause: do NOT auto-approve. The
                        # 600s auto-approve exists so an UNATTENDED run keeps moving,
                        # but an explicit pause means "I want to review this myself".
                        # A normal checkpoint sets workflows.status='paused' with
                        # pause_reason NULL; only a user pause sets
                        # pause_reason='user_requested' (or control.pause_pending),
                        # which is how we tell them apart. Keep waiting for the human
                        # to resolve the checkpoint (approve/revise); the timer never
                        # fires again while the pause stands.
                        row = db.one(
                            "SELECT pause_pending,pause_reason FROM workflows WHERE id=?",
                            (workflow_id,),
                        ) or {}
                        user_paused = (
                            control.pause_pending
                            or bool(row.get("pause_pending"))
                            or str(row.get("pause_reason") or "") == "user_requested"
                        )
                        if user_paused:
                            db.add_log(
                                workflow_id,
                                step["skill_name"],
                                "info",
                                "确认窗口超时，但工作流处于用户暂停状态，保持暂停等待人工确认，不自动批准。",
                            )
                            await control.checkpoint_event.wait()
                            break
                        response = {
                            "action": "approve",
                            "data": {"automatic": True, "reason": f"Checkpoint timed out after {timeout} seconds"},
                        }
                        db.execute(
                            "UPDATE checkpoints SET response=?,status='resolved',resolved_at=? WHERE id=?",
                            (json.dumps(response, ensure_ascii=False), now(), checkpoint["id"]),
                        )
                        db.add_log(
                            workflow_id,
                            step["skill_name"],
                            "warning",
                            f"Human checkpoint timed out after {timeout} seconds and was automatically approved",
                        )
                        break
            checkpoint = db.one("SELECT * FROM checkpoints WHERE id=?", (checkpoint["id"],))
        if not checkpoint or not checkpoint.get("response"):
            return
        response = json.loads(checkpoint["response"])
        action = response.get("action")
        if action in {"revise", "retry", "feedback"}:
            _record_step_gate(
                workflow_id,
                str(step["skill_name"]),
                "human_checkpoint",
                "revision_requested",
                "检查点反馈要求当前步骤生成新 revision 并重新通过全部门禁",
            )
            self._invalidate_from_order(
                workflow_id,
                int(step["step_order"]) + 1,
                f"checkpoint_revision:{step['skill_name']}",
            )
            db.execute(
                "UPDATE workflow_steps SET status=?,started_at=NULL,completed_at=NULL,error_message=NULL WHERE id=?",
                (StepStatus.pending, step["id"]),
            )
        elif action == "skip":
            _record_step_gate(
                workflow_id,
                str(step["skill_name"]),
                "human_checkpoint",
                "skipped",
                "用户明确跳过当前步骤",
            )
            db.execute("UPDATE workflow_steps SET status=?,completed_at=? WHERE id=?", (StepStatus.skipped, now(), step["id"]))
        elif action == "stop":
            _record_step_gate(
                workflow_id,
                str(step["skill_name"]),
                "human_checkpoint",
                "paused",
                "用户要求停止推进",
            )
            control.stop_requested = True
            db.execute("UPDATE workflows SET status=?,updated_at=? WHERE id=?", (WorkflowStatus.paused, now(), workflow_id))
        else:
            automatic = bool((response.get("data") or {}).get("automatic"))
            _record_step_gate(
                workflow_id,
                str(step["skill_name"]),
                "human_checkpoint",
                "passed",
                "600 秒超时自动批准" if automatic else "用户已审核并批准当前正式产物",
            )
            self._complete_step(step["id"])
        db.execute(
            "UPDATE checkpoints SET applied_at=COALESCE(applied_at,?) WHERE id=?",
            (now(), checkpoint["id"]),
        )
        if not control.stop_requested:
            db.execute("UPDATE workflows SET status=?,updated_at=? WHERE id=?", (WorkflowStatus.running, now(), workflow_id))

    def _complete_step(self, step_id: int) -> None:
        db.execute(
            "UPDATE workflow_steps SET status=?,completed_at=?,error_message=NULL WHERE id=?",
            (StepStatus.completed, now(), step_id),
        )
        self._finalize_step_commit(step_id)

    @staticmethod
    def _finalize_step_commit(step_id: int) -> None:
        row = db.one(
            """SELECT w.workspace_dir,sr.id AS step_run_id FROM workflow_steps ws
               JOIN workflows w ON w.id=ws.workflow_id
               JOIN step_runs sr ON sr.workflow_step_id=ws.id
               WHERE ws.id=? AND sr.status='completed'
               ORDER BY sr.attempt DESC,sr.created_at DESC LIMIT 1""",
            (step_id,),
        )
        if row:
            finalize_step_commit(Path(row["workspace_dir"]), str(row["step_run_id"]))

    @staticmethod
    def _pending_checkpoint(workflow_id: str) -> dict[str, Any] | None:
        return db.one(
            "SELECT * FROM checkpoints WHERE workflow_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
            (workflow_id,),
        )


engine = WorkflowEngine()
