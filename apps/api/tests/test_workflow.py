from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from amodeling.database import db, now
from amodeling.schemas import WorkflowCreate
from amodeling.services.workflow_engine import engine


def _quota_tex() -> str:
    figures = "\n".join(
        f"Figure \\ref{{fig:data{index}}}. "
        f"\\begin{{figure}}\\includegraphics{{figures/data-{index}.svg}}"
        f"\\caption{{Data figure {index}}}\\label{{fig:data{index}}}\\end{{figure}}"
        for index in range(1, 6)
    )
    tables = "\n".join(
        f"Table \\ref{{tab:{index}}}. "
        f"\\begin{{table}}\\caption{{Table {index} unit source}}\\label{{tab:{index}}}"
        f"\\begin{{tabular}}{{cc}}Metric & Value \\\\ A & {index} \\\\ B & {index + 1} \\\\ "
        "\\end{tabular}\\end{table}"
        for index in range(1, 6)
    )
    flow = (
        "Flow \\ref{fig:flow}. "
        "\\begin{figure}\\includegraphics{figures/html/paper-figure-html.svg}"
        "\\caption{Architecture flow}\\label{fig:flow}\\end{figure}"
    )
    return f"\n{figures}\n{flow}\n{tables}\n"


async def fake_runner(workflow: dict, step: dict) -> None:
    root = Path(workflow["workspace_dir"])
    for relative in step["output_files"]:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".json":
            path.write_text(json.dumps({"ok": True, "values": list(range(20))}), encoding="utf-8")
        elif path.suffix == ".py":
            path.write_text(
                "from pathlib import Path\nimport json\n\n"
                "def main():\n"
                "    values = list(range(100))\n"
                "    result = {'metric': 1, 'series': list(range(30))}\n"
                "    Path('figures').mkdir(exist_ok=True)\n"
                "    Path('figures/all_results.json').write_text(json.dumps(result), encoding='utf-8')\n"
                "    Path('RESULTS.md').write_text('# Results\\n\\nmetric = 1\\n' + ('reproducible result\\n' * 80), encoding='utf-8')\n"
                "    return {'count': len(values), 'sum': sum(values)}\n\n"
                "if __name__ == '__main__':\n    print(main())\n",
                encoding="utf-8",
            )
        elif path.suffix in {".pdf", ".docx"}:
            path.write_bytes(b"x" * 40000)
        else:
            content = "\n".join(f"## Section {index}\n" + ("meaningful content\n" * 120) for index in range(1, 7))
            if step["skill_name"] == "comp-code" and path.name == "RESULTS.md":
                content = "# Results\n\nmetric = 1\n" + ("reproducible result\n" * 80)
            if step["skill_name"] == "comp-modeling":
                content += "\n$x_1+y_1=z_1$\n$x_2+y_2=z_2$\n$x_3+y_3=z_3$\n"
            if step["skill_name"].startswith("comp-paper"):
                content = "摘要 关键词 假设 符号 参考文献 附录 abstract keywords assumption notation references appendix\n" + content
                if path.suffix == ".tex":
                    manifest = json.loads(
                        (root / "paper" / ".template-manifest.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    content = (
                        f"\\documentclass{{{manifest['document_class']}}}\n"
                        "\\begin{document}\n"
                        + content
                        + "\n\\end{document}\n"
                    )
            if step["skill_name"].startswith("comp-paper") and path.suffix == ".tex":
                content = content.replace("\n\\end{document}\n", _quota_tex() + "\\end{document}\n")
            path.write_text(content, encoding="utf-8")
    if step["skill_name"] == "comp-modeling":
        handoff = root / ".mas" / "handoffs" / "modeling.json"
        handoff.parent.mkdir(parents=True, exist_ok=True)
        handoff.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "subproblems": ["test"],
                    "sets": ["I"],
                    "variables": [{"name": "x", "domain": "real"}],
                    "units": {"x": "unit"},
                    "objectives": ["minimize test cost"],
                    "constraints": ["x >= 0"],
                    "data_contract": {"inputs": [], "outputs": ["objective"]},
                    "algorithm": {
                        "pseudocode": ["initialize", "iterate", "validate"],
                        "initialization": "zero",
                        "stopping": "converged",
                    },
                    "required_validation": ["finite output", "repeatable run"],
                    "unresolved_questions": [],
                    "forbidden_claims": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    if step["skill_name"] == "comp-code":
        results = root / "figures" / "all_results.json"
        results.parent.mkdir(exist_ok=True)
        series = list(range(30))
        dataset = {
            "dataset_id": "series",
            "semantic_type": "sequence",
            "columns": ["index", "value"],
            "units": {"index": "ordinal", "value": "unit"},
            "dimensions": [30, 2],
            "row_count": 30,
            "source_json_paths": ["$.metrics.series"],
            "source_artifact_versions": ["test-input-v1"],
            "sha256": "a" * 64,
            "data": [{"index": index, "value": value} for index, value in enumerate(series)],
        }
        results.write_text(
            json.dumps({
                "schema_version": 1, "run_id": "test-run", "random_seed": 1,
                "input_versions": {"fixture": "v1"}, "models": {"main": {"status": "ok"}},
                "metrics": {"metric": 1, "series": series}, "audits": {"finite": True},
                "plot_data": {
                    "datasets": [dataset],
                    "figure_candidates": [
                        {"figure_id": f"data-{index}", "dataset_ids": ["series"]}
                        for index in range(1, 6)
                    ],
                },
            }),
            encoding="utf-8",
        )
    if step["skill_name"] in {"paper-figure", "paper-figure-html", "paper-figure-drawio"}:
        figures = root / "figures"
        manifest_path = figures / "manifest.json"
        try:
            figure_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(figure_manifest.get("figures"), list):
                raise ValueError
        except (OSError, ValueError, json.JSONDecodeError):
            figure_manifest = {"schema_version": 1, "figures": []}
        if step["skill_name"] == "paper-figure":
            (root / "code" / "generate_figures.py").write_text(
                "from pathlib import Path\nPath('figures/test.svg').write_text('<svg>test</svg>')\n",
                encoding="utf-8",
            )
            for index in range(1, 6):
                asset = figures / f"data-{index}.svg"
                asset.write_text("<svg>" + (f"data-{index}" * 30) + "</svg>", encoding="utf-8")
                figure_manifest["figures"].append(
                    {
                        "figure_id": f"data-{index}",
                        "kind": "data",
                        "files": [f"figures/data-{index}.svg"],
                        "labels": [f"fig:data{index}"],
                        "source_json_paths": [f"$.series[{index - 1}]"],
                    }
                )
            asset = figures / "data-1.svg"
        elif step["skill_name"] == "paper-figure-drawio":
            asset = figures / "paper-figure-drawio.drawio"
        else:
            asset = figures / "html" / "paper-figure-html.svg"
            asset.parent.mkdir(parents=True, exist_ok=True)
            figure_manifest["figures"] = [
                item for item in figure_manifest["figures"] if item.get("figure_id") != "architecture-flow"
            ]
            figure_manifest["figures"].append(
                {
                    "figure_id": "architecture-flow",
                    "kind": "flow",
                    "files": ["figures/html/paper-figure-html.svg"],
                    "labels": ["fig:flow"],
                    "editable_source": "figures/html/paper-figure-html.svg",
                }
            )
        asset.write_text("<svg>" + ("diagram" * 30) + "</svg>", encoding="utf-8")
        manifest_path.write_text(json.dumps(figure_manifest), encoding="utf-8")
        (figures / "FIGURE_MANIFEST.md").write_text("# Figure manifest\n" + ("figure purpose and paper reference\n" * 10), encoding="utf-8")
    if step["skill_name"] in {"comp-compile-zh", "comp-compile-en"}:
        (root / "paper" / "COMPILE_REPORT.md").write_text(
            "# Compile report\n\n- Status: success\n- Layout audit: passed\n",
            encoding="utf-8",
        )
        (root / "CITATION_VERIFICATION_REPORT.md").write_text(
            "# Citation Verification Report\n\n- Cited records: 0\n- Verified: 0\n- Unresolved: 0\n",
            encoding="utf-8",
        )
    if step["skill_name"] == "docx-export":
        (root / "DOCX_FORMAT_CHECK_REPORT.md").write_text(
            "# DOCX format check\n\n- Status: passed\n", encoding="utf-8"
        )


async def wait_for(workflow_id: str, predicate, timeout: float = 20) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        workflow = db.workflow(workflow_id)
        if workflow and predicate(workflow):
            return workflow
        if workflow and workflow["status"] == "failed":
            logs = db.all(
                "SELECT step_name,level,message FROM workflow_logs WHERE workflow_id=? ORDER BY id",
                (workflow_id,),
            )
            raise AssertionError(f"workflow failed: {logs}")
        await asyncio.sleep(0.02)
    workflow = db.workflow(workflow_id)
    logs = db.all(
        "SELECT step_name,level,message FROM workflow_logs WHERE workflow_id=? ORDER BY id DESC LIMIT 20",
        (workflow_id,),
    )
    raise AssertionError(f"workflow state timeout: workflow={workflow}, logs={logs}")


@pytest.mark.asyncio
async def test_full_workflow_completes_without_checkpoints(seeded_user_connection):
    engine.runner = fake_runner
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="黄金样例",
            params={"skip_improvement_loop": True, "validation_mode": "fast"},
        )
    )
    await engine.start(workflow["id"])
    completed = await wait_for(workflow["id"], lambda item: item["status"] == "completed")
    assert all(step["status"] == "completed" for step in completed["steps"])
    assert (Path(completed["workspace_dir"]) / "paper" / "main.pdf").exists()


@pytest.mark.asyncio
async def test_checkpoint_pauses_and_can_be_approved(seeded_user_connection):
    engine.runner = fake_runner
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="检查点样例",
            params={"skip_improvement_loop": True, "validation_mode": "fast"},
            enable_checkpoints=True,
        )
    )
    await engine.start(workflow["id"])
    paused = await wait_for(workflow["id"], lambda item: item["steps"][0]["status"] == "waiting_checkpoint")
    assert paused["status"] == "paused"
    await engine.resolve_checkpoint(workflow["id"], "approve", {"comment": "通过"})
    second = await wait_for(workflow["id"], lambda item: item["steps"][1]["status"] == "waiting_checkpoint")
    assert second["steps"][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_user_pause_during_confirm_window_blocks_auto_approve(seeded_user_connection):
    """A user pause landing inside the confirm window must NOT be steam-rolled by
    the timeout auto-approve; the checkpoint stays pending until human action."""
    from amodeling.services.workflow_engine import WorkflowControl

    engine.runner = fake_runner
    workflow = engine.create(
        WorkflowCreate(
            template="comp_cumcm",
            title="暂停不自动批准样例",
            # 60s minimum floor, but we drive _wait_checkpoint directly so no real wait.
            params={"skip_improvement_loop": True, "validation_mode": "fast", "checkpoint_timeout_seconds": 60},
            enable_checkpoints=True,
        )
    )
    wid = workflow["id"]
    # Seed a pending human checkpoint on the first step without running the engine.
    step = db.workflow(wid)["steps"][0]
    db.execute("UPDATE workflow_steps SET status='waiting_checkpoint' WHERE id=?", (step["id"],))
    db.execute("UPDATE workflows SET status='paused' WHERE id=?", (wid,))
    db.execute(
        "INSERT INTO checkpoints(workflow_id,step_name,checkpoint_type,data,status,created_at) VALUES(?,?,?,?,?,?)",
        (wid, step["skill_name"], "approve", "{}", "pending", now()),
    )
    # User pause is active, and force the timeout to fire immediately.
    control = WorkflowControl()
    control.pause_pending = True
    db.execute("UPDATE workflows SET pause_pending=1,pause_reason='user_requested' WHERE id=?", (wid,))

    async def resolve_after_delay():
        await asyncio.sleep(0.1)
        # The human eventually confirms; only THEN may it proceed.
        control.checkpoint_event.set()

    # Patch the per-call timeout to ~0 so the auto-approve branch would fire instantly
    # if the pause were ignored. The step_run row for _finalize/_complete is absent,
    # so we only assert the checkpoint is NOT auto-resolved while paused.
    original = db.workflow(wid)["params"]
    db.execute("UPDATE workflows SET params=? WHERE id=?",
               (json.dumps({**original, "checkpoint_timeout_seconds": 60}, ensure_ascii=False), wid))

    resolver = asyncio.create_task(resolve_after_delay())
    # Monkeypatch asyncio.wait_for used inside _wait_checkpoint to raise immediately
    # once, then behave normally, simulating an expired confirm window under pause.
    import amodeling.services.workflow_engine as we
    calls = {"n": 0}
    real_wait_for = asyncio.wait_for

    async def fake_wait_for(coro, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            # close the coroutine we were handed and simulate a timeout
            coro.close()
            raise TimeoutError
        return await real_wait_for(coro, timeout)

    we.asyncio.wait_for = fake_wait_for
    try:
        await engine._wait_checkpoint(wid, step, control)
    finally:
        we.asyncio.wait_for = real_wait_for
        resolver.cancel()

    # The checkpoint must NOT have been auto-approved by the timeout: its only
    # resolution came from the explicit human event (control.checkpoint_event).
    cp = db.one("SELECT status,response FROM checkpoints WHERE workflow_id=?", (wid,))
    resp = json.loads(cp["response"]) if cp and cp["response"] else {}
    assert not (resp.get("data") or {}).get("automatic"), "timeout auto-approved despite user pause"
