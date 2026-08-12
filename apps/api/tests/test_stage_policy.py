from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from amodeling.services.workflow_engine import WorkflowEngine
from amodeling.services.policy import ROOT_TERMINAL_TOOL, policy_for_step
from amodeling.services.tools import WorkspaceTools
from amodeling.skills import load_skill_manifest


def _write_valid_modeling_contract(root: Path) -> Path:
    (root / "MODELING_REPORT.md").write_text(
        "# Variables\n# Assumptions\n# Objective\n# Constraints\n# Algorithm\n"
        "$x+y=z$\n$x-y=0$\n$x\\geq 0$\nThe algorithm is specified as pseudocode only.\n",
        encoding="utf-8",
    )
    handoff = root / ".mas" / "handoffs" / "modeling.json"
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "subproblems": ["one"],
                "sets": ["I"],
                "variables": ["x"],
                "units": {"x": "unit"},
                "objectives": ["minimize cost"],
                "constraints": ["x >= 0"],
                "data_contract": {"inputs": [], "outputs": []},
                "algorithm": {
                    "pseudocode": ["initialize", "iterate"],
                    "initialization": "x = 0",
                    "stopping_conditions": ["converged"],
                },
                "required_validation": ["feasibility"],
            }
        ),
        encoding="utf-8",
    )
    return handoff


def test_every_agent_skill_has_executable_path_policy() -> None:
    names = (
        "comp-prob-analysis",
        "comp-modeling",
        "comp-code",
        "comp-stats-topic",
        "paper-figure",
        "paper-figure-html",
        "paper-figure-drawio",
        "comp-paper-zh",
        "comp-paper-en",
        "comp-paper-zh-docx",
        "comp-paper-en-docx",
        "auto-paper-improvement-loop",
    )
    for name in names:
        manifest = load_skill_manifest(name)
        assert manifest.version
        assert manifest.required_tools
        assert manifest.read_globs
        assert manifest.write_globs


def test_autonomous_stage_skills_expose_recovery_tools_and_root_command_access() -> None:
    expected = {
        "comp-prob-analysis": {
            "read_document", "render_document_page", "extract_document_tables",
            "ocr_document_page", "web_search", "web_fetch",
        },
        "comp-stats-topic": {
            "read_document", "render_document_page", "extract_document_tables",
            "ocr_document_page", "query_dataset", "web_search",
        },
        "comp-modeling": {"query_json", "web_search", "web_fetch"},
        "comp-code": {"read_document", "render_document_page", "web_search", "web_fetch"},
        "paper-figure": {"profile_dataset", "query_dataset"},
        "paper-figure-html": {"list_files", "artifact_summary", "read_file_section"},
        "paper-figure-drawio": {"list_files", "artifact_summary", "read_file_section"},
        "comp-paper-zh": {"query_json", "query_dataset", "apply_patch_batch"},
        "auto-paper-improvement-loop": {
            "query_json", "query_dataset", "apply_patch_batch",
        },
    }
    for skill_name, required in expected.items():
        actual = set(load_skill_manifest(skill_name).required_tools)
        assert required <= actual, (skill_name, required - actual)
        assert not ({"powershell", "cmd", "bash", "shell"} & actual)
        assert policy_for_step(skill_name).can_use_tool(ROOT_TERMINAL_TOOL)


@pytest.mark.asyncio
async def test_modeling_policy_rejects_persistent_solver_but_allows_handoff(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path, policy_for_step("comp-modeling"))

    denied = json.loads(
        await tools.call("write_file", {"path": "modeling/solve.py", "content": "print('bad')"})
    )
    assert denied["code"] == "policy_denied"
    assert not (tmp_path / "modeling" / "solve.py").exists()

    accepted = json.loads(
        await tools.call(
            "write_file",
            {
                "path": ".mas/handoffs/modeling.json",
                "content": json.dumps({"schema_version": 1, "subproblems": []}),
            },
        )
    )
    assert accepted["ok"] is True

    experiment = json.loads(await tools.call("scratch_python", {"code": "print(6 * 7)"}))
    assert experiment["exit_code"] == 0
    assert experiment["stdout"].strip() == "42"
    assert experiment["ephemeral"] is True
    assert not list(tmp_path.rglob("scratch.py"))


@pytest.mark.asyncio
async def test_scratch_python_rejects_network_external_paths_and_sensitive_imports(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path, policy_for_step("comp-modeling"))

    for code in (
        "import socket\nsocket.create_connection(('example.com', 443))",
        "import os\nprint(os.environ.get('MAS_DATA_DIR'))",
        "print(open('C:/Users/asus/secret.txt').read())",
        "print(__import__('subprocess'))",
    ):
        result = json.loads(await tools.call("scratch_python", {"code": code}))
        assert "isolation rejected" in result["error"]


@pytest.mark.asyncio
async def test_scratch_python_uses_minimal_non_workspace_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict = {}

    async def fake_bounded(command, *, cwd, timeout, env):
        captured.update({"command": command, "cwd": cwd, "timeout": timeout, "env": env})
        return SimpleNamespace(timed_out=False, returncode=0, stdout=b"ok\n", stderr=b"")

    monkeypatch.setenv("MAS_DATA_DIR", str(tmp_path / "sensitive-data"))
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    monkeypatch.setattr("amodeling.services.tools.run_bounded_process", fake_bounded)
    tools = WorkspaceTools(tmp_path, policy_for_step("comp-modeling"))

    result = json.loads(await tools.call("scratch_python", {"code": "print(2 + 2)"}))

    assert result["exit_code"] == 0
    assert "MAS_DATA_DIR" not in captured["env"]
    assert "OPENAI_API_KEY" not in captured["env"]
    assert captured["env"]["PYTHONNOUSERSITE"] == "1"
    assert Path(captured["cwd"]).resolve() != tmp_path.resolve()
    assert Path(captured["env"]["HOME"]).resolve() == Path(captured["cwd"]).resolve()


@pytest.mark.asyncio
async def test_query_dataset_allows_only_registered_dataset_selects(tmp_path: Path) -> None:
    data = tmp_path / "user_data" / "sample.csv"
    data.parent.mkdir()
    data.write_text("category,value\na,1\na,2\nb,3\n", encoding="utf-8")
    tools = WorkspaceTools(tmp_path, policy_for_step("comp-modeling"))

    allowed = json.loads(
        await tools.call(
            "query_dataset",
            {
                "path": "user_data/sample.csv",
                "sql": "WITH totals AS (SELECT category, SUM(value) AS value FROM dataset GROUP BY category) SELECT * FROM totals ORDER BY category",
            },
        )
    )
    assert allowed == [{"category": "a", "value": 3.0}, {"category": "b", "value": 3.0}]

    attacks = (
        "SELECT * FROM read_csv_auto('C:/Users/asus/secret.csv')",
        "SELECT * FROM dataset JOIN read_parquet('C:/secret.parquet') AS x ON true",
        "SELECT * FROM other",
        "SELECT * FROM dataset; ATTACH 'C:/secret.db' AS stolen",
        "COPY (SELECT * FROM dataset) TO 'C:/leak.csv'",
        "INSTALL httpfs",
        "SELECT '/etc/passwd' FROM dataset",
    )
    for sql in attacks:
        denied = json.loads(
            await tools.call(
                "query_dataset", {"path": "user_data/sample.csv", "sql": sql}
            )
        )
        assert "error" in denied, sql


@pytest.mark.asyncio
async def test_code_policy_cannot_read_or_execute_legacy_modeling_script(tmp_path: Path) -> None:
    legacy = tmp_path / "modeling" / "solve_pipeline.py"
    legacy.parent.mkdir()
    legacy.write_text("print('legacy')", encoding="utf-8")
    tools = WorkspaceTools(tmp_path, policy_for_step("comp-code"))

    read_result = json.loads(await tools.call("read_file", {"path": "modeling/solve_pipeline.py"}))
    run_result = json.loads(await tools.call("run_python", {"path": "modeling/solve_pipeline.py"}))

    assert read_result["code"] == "policy_denied"
    assert run_result["code"] == "policy_denied"


def test_modeling_handoff_accepts_manifest_stopping_conditions(tmp_path: Path) -> None:
    _write_valid_modeling_contract(tmp_path)

    WorkflowEngine._validate_stage_contract(
        tmp_path, {"skill_name": "comp-modeling"}
    )


@pytest.mark.parametrize(
    ("mutation", "message"),
    (
        (
            lambda handoff, root: handoff["algorithm"].update(
                {"implementation": {"solver_code": "import gurobipy"}}
            ),
            "formal implementation",
        ),
        (
            lambda handoff, root: (root / "MODELING_REPORT.md").write_text(
                "# A\n# B\n# C\n# D\n# E\n```python\nimport scipy.optimize\n```\n",
                encoding="utf-8",
            ),
            "formal solver code",
        ),
    ),
)
def test_modeling_contract_rejects_implementation_and_final_values(
    tmp_path: Path, mutation, message: str
) -> None:
    handoff_path = _write_valid_modeling_contract(tmp_path)
    handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    mutation(handoff, tmp_path)
    handoff_path.write_text(json.dumps(handoff), encoding="utf-8")

    # 2026-07-27 gate redesign: _validate_stage_contract is now ADVISORY. It no
    # longer raises (a raise here would pause an unattended 100-problem run); it
    # RETURNS the issues so the driver can log them and let the modeling agent
    # improve on the next round. The detection itself is unchanged — the
    # violation must still appear in the returned list.
    issues = WorkflowEngine._validate_stage_contract(
        tmp_path, {"skill_name": "comp-modeling"}
    )
    assert any(message in issue for issue in issues), (message, issues)

def test_modeling_contract_allows_parameters_and_optimality_properties(tmp_path: Path) -> None:
    _write_valid_modeling_contract(tmp_path)
    (tmp_path / "MODELING_REPORT.md").write_text(
        "# A\n# B\n# C\n# D\n# E\n"
        "单位费用为 1291 元/米，支网约束 B=30 km，站点数 n=180。\n"
        "正边成本保证至少存在同等或更优的无环最优解，因此 I 型树以 0 为根。\n"
        "这只是模型性质与输入参数，并非已经计算出的最终方案。\n",
        encoding="utf-8",
    )

    WorkflowEngine._validate_stage_contract(
        tmp_path, {"skill_name": "comp-modeling"}
    )


def test_modeling_contract_leaves_final_numeric_claims_to_model_reviewer(tmp_path: Path) -> None:
    _write_valid_modeling_contract(tmp_path)
    (tmp_path / "MODELING_REPORT.md").write_text(
        "# A\n# B\n# C\n# D\n# E\n$x+y=z$\n最终最优值为 29087.8183 万元。\n",
        encoding="utf-8",
    )

    WorkflowEngine._validate_stage_contract(
        tmp_path, {"skill_name": "comp-modeling"}
    )
