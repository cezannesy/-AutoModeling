from __future__ import annotations

from dataclasses import dataclass
import json
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..database import db, now
from typing import Literal


GateSeverity = Literal["hard", "advisory", "info"]

GATE_REGISTRY_VERSION = 6


@dataclass(frozen=True)
class GateDefinition:
    name: str
    applies_to: tuple[str, ...]
    severity: GateSeverity
    cache_scope: Literal["none", "inputs", "workspace"]
    fast_skippable: bool
    evidence_required: bool


# Delivery-gate policy (2026-07-27 redesign): the workflow must run end-to-end
# without a human. Only checks that (a) guard a real deliverable and (b) almost
# never false-positive stay HARD (blocking, then routed to the step's own agent
# for a bounded repair loop). Everything else is ADVISORY: it still runs and its
# findings are recorded/fed to the agent, but it can never block or pause the
# run. The single hard semantic check is ``data_profile`` — RESULTS.md must be
# strictly valid, finite JSON, because downstream modeling/figure/paper steps
# genuinely parse it. (required_outputs, deterministic_delivery, and
# authoritative_execution are hard too, but those live in the workflow engine,
# not this semantic registry.)
_DEFINITIONS = (
    GateDefinition("data_profile", ("result-dependent",), "hard", "inputs", False, True),
    # Second hard semantic check, same bar as data_profile: it guards the core
    # deliverable (no numbers => no figures and no paper) and cannot
    # false-positive, because it fires only when EVERY subproblem's main is
    # empty. A run that solved nothing must go back to comp-code's own bounded
    # repair loop instead of shipping an empty all_results.json downstream.
    GateDefinition("numeric_results_present", ("comp-code",), "hard", "inputs", False, True),
    # Advisory: the convergence key is a convention, and an exactly-solved subproblem
    # legitimately has no search trace, so this informs the improvement loop rather
    # than blocking a run that may be correct.
    GateDefinition("search_effort_evidence", ("comp-code",), "advisory", "inputs", False, True),
    # Advisory: the constraint rows are free prose, so matching them to verdict keys is
    # heuristic. It reports that a declared constraint was never evaluated — the exact
    # gap that let a modulus 24% above its own computed Voigt bound ship unchallenged.
    GateDefinition("constraint_verdicts", ("comp-code",), "advisory", "inputs", False, True),
    # Advisory: the check names are a MAS convention and a few problems have no
    # meaningful degenerate case. Distinct from range checks — a dropped term, flipped
    # sign, wrong coordinate origin or 10^3 unit slip leaves the result inside its
    # plausible range, so only a case with a KNOWN answer can expose it.
    GateDefinition("formula_verification", ("comp-code",), "advisory", "inputs", False, True),
    GateDefinition("capability_audit", ("*",), "advisory", "inputs", True, False),
    GateDefinition("modeling_coverage", ("comp-prob-analysis", "comp-modeling"), "advisory", "inputs", True, False),
    GateDefinition("claim_code_check", ("comp-code",), "advisory", "inputs", True, False),
    GateDefinition("leakage_audit", ("comp-code",), "advisory", "inputs", True, False),
    GateDefinition("paper_claim_check", ("comp-paper-*",), "advisory", "inputs", True, False),
    GateDefinition("plot_data_contract", ("comp-code",), "advisory", "inputs", True, False),
    GateDefinition("figure_integrity", ("figure-and-final",), "advisory", "inputs", True, False),
    GateDefinition("figure_pixels", ("figure-and-final",), "advisory", "inputs", True, False),
    GateDefinition("figure_health", ("figure-and-final",), "advisory", "inputs", True, False),
    GateDefinition("figure_manifest", ("figure-and-final",), "advisory", "inputs", True, False),
    # Measures the produced figure PDFs themselves — effective label size at the
    # on-page scale, canvas aspect, whitespace balance and centring. Nothing
    # covered this before, which is why flow charts kept shipping tiny and
    # off-centre. Advisory because legitimate small annotations exist; the
    # findings reach the agent and the improvement loop, which can redraw.
    GateDefinition("figure_geometry", ("figure-and-final",), "advisory", "inputs", True, False),
    GateDefinition("paper_structure", ("comp-paper-*",), "advisory", "inputs", True, False),
    GateDefinition("document_quota", ("comp-paper-*",), "advisory", "inputs", True, False),
    GateDefinition("template_integrity", ("paper-and-final",), "advisory", "inputs", True, False),
    GateDefinition("delivery_audit", ("final",), "advisory", "inputs", True, False),
)

GATE_REGISTRY = {definition.name: definition for definition in _DEFINITIONS}

if len(GATE_REGISTRY) != len(_DEFINITIONS):
    raise RuntimeError("GateRegistry contains duplicate definitions")

# Checks allowed to remain blocking. Anything not listed here is downgraded to a
# warning even if a check function emitted "error" — this is the single choke
# point that enforces the advisory-by-default policy, including for check names
# that predate the registry.
HARD_CHECKS = frozenset(name for name, d in GATE_REGISTRY.items() if d.severity == "hard")


def effective_finding_level(check: str, level: str) -> str:
    """Downgrade every non-hard check to at most a warning.

    Only checks explicitly marked ``hard`` in the registry may block delivery.
    Advisory checks — and any unregistered check name — have an ``error`` level
    coerced to ``warning`` so a single strict sub-check can never crash or pause
    the workflow; its finding is still recorded and handed to the agent.
    """
    definition = GATE_REGISTRY.get(check)
    if definition is not None and definition.severity == "info":
        return "info"
    if check in HARD_CHECKS:
        return level
    return "warning" if level == "error" else level


def serialized_gate_registry() -> dict[str, object]:
    return {
        "version": GATE_REGISTRY_VERSION,
        "gates": [
            {
                "name": item.name,
                "applies_to": list(item.applies_to),
                "severity": item.severity,
                "cache_scope": item.cache_scope,
                "fast_skippable": item.fast_skippable,
                "evidence_required": item.evidence_required,
            }
            for item in _DEFINITIONS
        ],
    }


@dataclass(frozen=True)
class GateExecution:
    gate_name: str
    status: str
    findings: tuple[Any, ...]
    evidence: dict[str, Any]
    reused: bool = False


class GateEngine:
    """Single deterministic gate entry point with version-based reuse.

    The cache key uses durable execution/version IDs. It never recursively hashes the
    workspace and never treats an LLM claim as gate evidence.
    """

    @staticmethod
    def _input_version_key(
        workflow_id: str, step_run_id: str, gate_name: str
    ) -> str:
        tool = db.one(
            "SELECT id FROM tool_executions WHERE step_run_id=? AND status='completed' "
            "ORDER BY completed_at DESC,id DESC LIMIT 1",
            (step_run_id,),
        )
        artifacts = db.all(
            "SELECT id,version FROM artifact_versions WHERE step_run_id=? "
            "ORDER BY file_path,version",
            (step_run_id,),
        )
        return "|".join(
            (
                f"workflow:{workflow_id}",
                f"step-run:{step_run_id}",
                f"gate:{gate_name}@{GATE_REGISTRY_VERSION}",
                f"tool:{(tool or {}).get('id') or 'none'}",
                "artifacts:" + ",".join(f"{row['id']}@{row['version']}" for row in artifacts),
            )
        )

    def run_semantic(
        self,
        workspace: Path,
        workflow: dict[str, Any],
        step: dict[str, Any],
        step_run_id: str,
    ) -> GateExecution:
        gate_name = "semantic_quality"
        key = self._input_version_key(str(workflow["id"]), step_run_id, gate_name)
        cached = db.one(
            "SELECT evidence FROM gate_runs WHERE step_run_id=? AND gate_name=? "
            "AND registry_version=? AND input_hash=? AND status='passed' "
            "ORDER BY completed_at DESC LIMIT 1",
            (step_run_id, gate_name, GATE_REGISTRY_VERSION, key),
        )
        if cached:
            return GateExecution(
                gate_name, "passed", (), json.loads(cached.get("evidence") or "{}"), True
            )

        from .quality import run_quality_gate

        started = time.perf_counter()
        run_id = f"gate_{uuid4().hex}"
        try:
            report = run_quality_gate(workspace, step, workflow["params"])
            findings = tuple(report.findings)
            evidence = {
                "finding_count": len(findings),
                "levels": [str(item.level) for item in findings],
            }
            status = "passed"
        except Exception as exc:
            findings = ()
            evidence = {"error": str(exc), "error_type": type(exc).__name__}
            status = "failed"
            error = exc
        duration_ms = (time.perf_counter() - started) * 1000
        db.execute(
            "INSERT INTO gate_runs(id,workflow_id,step_run_id,gate_name,registry_version,"
            "input_hash,status,severity,evidence,duration_ms,created_at,completed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(step_run_id,gate_name,registry_version,input_hash) DO UPDATE SET "
            "status=excluded.status,severity=excluded.severity,evidence=excluded.evidence,"
            "duration_ms=excluded.duration_ms,completed_at=excluded.completed_at",
            (
                run_id,
                workflow["id"],
                step_run_id,
                gate_name,
                GATE_REGISTRY_VERSION,
                key,
                status,
                "hard",
                json.dumps(evidence, ensure_ascii=False),
                duration_ms,
                now(),
                now(),
            ),
        )
        if status == "failed":
            raise error
        return GateExecution(gate_name, status, findings, evidence)

    def record_result(
        self,
        *,
        workflow_id: str,
        step_run_id: str,
        gate_name: str,
        status: str,
        evidence: str | dict[str, Any],
        severity: GateSeverity = "hard",
    ) -> GateExecution:
        """Persist non-semantic deterministic gates through the same registry.

        Candidate generation and atomic commit are state transitions rather than
        scientific gates; every actual validation result reaches this method or
        ``run_semantic``. No file bytes are re-read to build the evidence key.
        """
        payload = evidence if isinstance(evidence, dict) else {"detail": evidence}
        db.execute(
            "INSERT INTO gate_runs(id,workflow_id,step_run_id,gate_name,registry_version,"
            "input_hash,status,severity,evidence,duration_ms,created_at,completed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,?,?) "
            "ON CONFLICT(step_run_id,gate_name,registry_version,input_hash) DO UPDATE SET "
            "status=excluded.status,severity=excluded.severity,evidence=excluded.evidence,"
            "duration_ms=excluded.duration_ms,completed_at=excluded.completed_at",
            (
                f"gate_{uuid4().hex}", workflow_id, step_run_id, gate_name,
                GATE_REGISTRY_VERSION,
                self._input_version_key(workflow_id, step_run_id, gate_name),
                status, severity, json.dumps(payload, ensure_ascii=False), now(), now(),
            ),
        )
        return GateExecution(gate_name, status, (), payload)


gate_engine = GateEngine()
