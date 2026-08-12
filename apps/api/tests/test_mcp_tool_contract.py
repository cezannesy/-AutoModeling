from __future__ import annotations

import json
import base64
import subprocess
import sys
from pathlib import Path

import pytest

from amodeling.services.mcp_stdio import (
    McpStdioServer,
    READ_ONLY_TOOLS,
    _mcp_schema,
    _replace_lone_surrogates,
    _wire_safe_json,
)
from amodeling.services.network_broker import BrokerResponse
from amodeling.services.policy import StepPolicy
from amodeling.services.tools import WorkspaceTools
from amodeling.database import db
from amodeling.schemas import WorkflowCreate
from amodeling.services.workflow_engine import engine


# Stateful background-job tools: they need a workflow context and a sequenced
# job_id (start→poll→read→stop) plus a real detached process, so they cannot run
# in the flat "each tool with static args" loop; they have a dedicated lifecycle
# test in test_python_jobs.py. They ARE part of the catalog and must be enumerated.
JOB_TOOLS = {"start_python_job", "poll_python_job", "read_job_log", "stop_python_job"}

# Figure render tools spawn a real Electron (printToPDF) / draw.io subprocess and
# need a workspace HTML/.drawio input, so they cannot run in the flat static-args
# loop; they ARE part of the catalog and must be enumerated.
RENDER_TOOLS = {"render_html_pdf", "render_drawio_pdf"}

EXPECTED_TOOLS = {
    "list_files", "read_file", "read_files", "read_file_section", "search_files",
    "query_json", "profile_dataset", "query_dataset", "artifact_summary",
    "write_file", "replace_text", "apply_patch_batch", "run_python", "run_command", "scratch_python",
    "web_search", "web_fetch", "scholar_search",
    "read_document", "render_document_page", "extract_document_tables", "ocr_document_page",
} | JOB_TOOLS | RENDER_TOOLS


def _policy() -> StepPolicy:
    return StepPolicy(
        skill_name="all-tools-contract",
        allowed_tools=frozenset(EXPECTED_TOOLS),
        read_globs=("**",),
        write_globs=("**",),
        execute_globs=("code/*.py", "code/**/*.py"),
        required_outputs=(),
    )


def _prepare(root: Path) -> None:
    (root / "user_data").mkdir()
    (root / "code").mkdir()
    (root / "user_data/readme.txt").write_text("probe-marker\nsecond line\n", encoding="utf-8")
    (root / "user_data/second.txt").write_text("second\n", encoding="utf-8")
    (root / "user_data/data.json").write_text('{"items":[{"value":2},{"value":3}]}', encoding="utf-8")
    (root / "user_data/data.csv").write_text("id,value\n1,2\n2,3\n", encoding="utf-8")
    (root / "code/main.py").write_text("print('run-ok')\n", encoding="utf-8")
    (root / "code/replace.txt").write_text("alpha", encoding="utf-8")
    (root / "code/patch.txt").write_text("alpha", encoding="utf-8")
    from docx import Document

    document = Document()
    document.add_paragraph("document marker")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "name"
    table.cell(0, 1).text = "value"
    table.cell(1, 0).text = "alpha"
    table.cell(1, 1).text = "1"
    document.save(root / "user_data/document.docx")


@pytest.mark.asyncio
async def test_mcp_catalog_is_complete_and_uses_portable_core_schema(tmp_path: Path) -> None:
    _prepare(tmp_path)
    server = McpStdioServer(tmp_path, _policy())
    response = await server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    schemas = {item["name"]: item for item in response["result"]["tools"]}

    assert set(schemas) == EXPECTED_TOOLS
    for schema in schemas.values():
        assert set(schema) == {"name", "description", "inputSchema"}
    assert schemas["search_files"]["inputSchema"]["properties"]["mode"] == {
        "type": "string",
        "enum": ["regex", "literal", "auto"],
        "default": "auto",
    }
    assert schemas["run_command"]["inputSchema"]["properties"]["shell"]["enum"] == ["powershell", "cmd", "bash"]


@pytest.mark.asyncio
async def test_run_command_executes_in_workspace(tmp_path: Path) -> None:
    _prepare(tmp_path)
    tools = WorkspaceTools(tmp_path, _policy())

    result = json.loads(await tools.call("run_command", {"shell": "cmd", "command": "echo command-ok"}))

    assert result["exit_code"] == 0
    assert "command-ok" in result["stdout"]


def test_reviewer_policy_exposes_run_command_for_terminal_diagnostics(tmp_path: Path) -> None:
    policy = StepPolicy(
        skill_name="reviewer-subagent",
        allowed_tools=frozenset({"read_file", "run_command"}),
        read_globs=("**",),
        write_globs=(),
        execute_globs=(),
        required_outputs=(),
    )

    names = {tool["function"]["name"] for tool in WorkspaceTools(tmp_path, policy).schemas()}

    assert names == {"read_file", "run_command"}


@pytest.mark.asyncio
async def test_list_files_directory_double_star_includes_descendant_files(tmp_path: Path) -> None:
    _prepare(tmp_path)
    tools = WorkspaceTools(tmp_path, _policy())

    records = json.loads(await tools.list_files({"patterns": ["user_data/**"]}))

    assert {record["path"] for record in records} == {
        "user_data/data.csv",
        "user_data/data.json",
        "user_data/document.docx",
        "user_data/readme.txt",
        "user_data/second.txt",
    }


def test_mcp_stdio_decodes_utf8_chinese_and_accepts_line_aliases(tmp_path: Path) -> None:
    api_root = Path(__file__).resolve().parents[1]
    bootstrap = (
        "import runpy,sys;"
        f"sys.path.insert(0,{str(api_root)!r});"
        "runpy.run_module('amodeling.services.mcp_stdio',run_name='__main__')"
    )
    process = subprocess.Popen(
        [
            sys.executable, "-c", bootstrap, str(tmp_path), "comp-prob-analysis",
            json.dumps(["PROBLEM_ANALYSIS.md"]), "", "",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin and process.stdout
    requests = [
        {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        },
        {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {
                "name": "write_file",
                "arguments": {"path": "PROBLEM_ANALYSIS.md", "content": "第一行：管道最优铺设\n第二行：中文完整"},
            },
        },
        {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {
                "name": "read_file_section",
                "arguments": {"path": "PROBLEM_ANALYSIS.md", "start_line": 1, "end_line": 2},
            },
        },
    ]
    for request in requests:
        process.stdin.write((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
    process.stdin.flush()
    responses = [json.loads(process.stdout.readline()) for _ in requests]
    process.terminate()
    process.wait(timeout=5)

    assert responses[1]["result"]["isError"] is False
    assert responses[2]["result"]["isError"] is False
    assert "第一行：管道最优铺设" in responses[2]["result"]["content"][0]["text"]
    assert (tmp_path / "PROBLEM_ANALYSIS.md").read_text(encoding="utf-8").startswith("第一行：管道最优铺设")


@pytest.mark.asyncio
async def test_read_file_recovers_windows_cp936_echo_of_utf8_filename(tmp_path: Path) -> None:
    (tmp_path / "user_data").mkdir()
    expected = tmp_path / "user_data" / "管道的最优铺设问题_extracted.txt"
    expected.write_text("题面正文", encoding="utf-8")
    tools = WorkspaceTools(tmp_path, _policy())
    mojibake = "user_data/管道的最优铺设问题_extracted.txt".encode("utf-8").decode("cp936")

    result = await tools.read_file({"path": mojibake, "max_lines": 10})

    assert "题面正文" in result


@pytest.mark.asyncio
async def test_every_registered_production_tool_executes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(tmp_path)
    tools = WorkspaceTools(tmp_path, _policy())

    async def fake_get(url: str, **_: object) -> BrokerResponse:
        if "duckduckgo" in url:
            body = b'<div class="result"><a class="result__a" href="https://example.com">Result</a><div class="result__snippet">Snippet</div></div>'
            content_type = "text/html"
        elif "semanticscholar" in url:
            body = json.dumps({"data": [{"title": "Paper", "authors": [], "year": 2026, "externalIds": {"DOI": "10.1/test"}}]}).encode()
            content_type = "application/json"
        else:
            body = b"<html><body>public page</body></html>"
            content_type = "text/html"
        return BrokerResponse(url=url, status_code=200, headers={"content-type": content_type}, content=body)

    monkeypatch.setattr(tools._network, "get", fake_get)
    arguments = {
        "list_files": {"patterns": ["user_data/**", "code/**"]},
        "read_file": {"path": "user_data/readme.txt", "max_lines": 10},
        "read_files": {"paths": ["user_data/readme.txt", "user_data/second.txt"]},
        "read_file_section": {"path": "user_data/readme.txt", "start": 1, "end": 2},
        "search_files": {"pattern": "probe-marker", "glob": "user_data/**"},
        "query_json": {"path": "user_data/data.json", "json_path": "$.items"},
        "profile_dataset": {"path": "user_data/data.csv"},
        "query_dataset": {"path": "user_data/data.csv", "sql": "SELECT SUM(value) AS total FROM dataset"},
        "artifact_summary": {"paths": ["user_data/readme.txt"]},
        "write_file": {"path": "code/generated.txt", "content": "created"},
        "replace_text": {"path": "code/replace.txt", "old": "alpha", "new": "beta"},
        "apply_patch_batch": {"edits": [{"path": "code/patch.txt", "old": "alpha", "new": "gamma"}]},
        "run_python": {"path": "code/main.py", "timeout": 30},
        "run_command": {"shell": "cmd", "command": "echo command-catalog"},
        "scratch_python": {"code": "print('scratch-ok')", "timeout": 30},
        "web_search": {"query": "probe", "max_results": 1},
        "web_fetch": {"url": "https://example.com", "max_chars": 1000},
        "scholar_search": {"query": "modeling", "max_results": 1},
        "read_document": {"path": "user_data/document.docx"},
        "extract_document_tables": {"path": "user_data/document.docx"},
        "render_document_page": {"path": "user_data/image.png", "page": 1},
        "ocr_document_page": {"path": "user_data/image.png", "page": 1},
    }

    (tmp_path / "user_data/image.png").write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
    )

    monkeypatch.setattr(
        tools,
        "_ocr_image",
        lambda _raw, _language: "ocr marker",
    )

    for name in sorted(EXPECTED_TOOLS - JOB_TOOLS - RENDER_TOOLS):
        raw = await tools.call(name, arguments[name])
        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            result = raw
        assert not (isinstance(result, dict) and result.get("error")), (name, result)
        assert result not in (None, ""), name

    assert (tmp_path / "code/generated.txt").read_text("utf-8") == "created"
    assert (tmp_path / "code/replace.txt").read_text("utf-8") == "beta"
    assert (tmp_path / "code/patch.txt").read_text("utf-8") == "gamma"


@pytest.mark.asyncio
async def test_recoverable_tool_failure_is_visible_but_not_terminal(tmp_path: Path) -> None:
    _prepare(tmp_path)
    server = McpStdioServer(tmp_path, _policy())

    response = await server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"path": "missing.txt"}},
    })

    assert response["result"]["isError"] is False
    payload = json.loads(response["result"]["content"][0]["text"])
    assert payload["code"] == "recoverable_tool_error"


@pytest.mark.asyncio
async def test_policy_failure_remains_terminal(tmp_path: Path) -> None:
    _prepare(tmp_path)
    policy = StepPolicy(
        skill_name="readonly", allowed_tools=frozenset({"write_file"}),
        read_globs=("**",), write_globs=(), execute_globs=(), required_outputs=(),
    )
    server = McpStdioServer(tmp_path, policy)

    response = await server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "write_file", "arguments": {"path": "forbidden.txt", "content": "x"}},
    })

    assert response["result"]["isError"] is True
    payload = json.loads(response["result"]["content"][0]["text"])
    assert payload["code"] == "policy_denied"


@pytest.mark.asyncio
async def test_rendered_document_image_is_not_duplicated_in_structured_content(
    tmp_path: Path,
) -> None:
    _prepare(tmp_path)
    image_path = tmp_path / "tiny.png"
    image_path.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
    )
    server = McpStdioServer(tmp_path, _policy())

    response = await server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "render_document_page", "arguments": {"path": "tiny.png"}},
    })

    result = response["result"]
    assert [item["type"] for item in result["content"]] == ["text", "image"]
    assert "mcp_image" not in result["structuredContent"]["value"]
    assert "data" not in result["structuredContent"]["value"]


@pytest.mark.asyncio
async def test_read_cache_generation_survives_mcp_process_restart(tmp_path: Path) -> None:
    _prepare(tmp_path)
    workflow = engine.create(WorkflowCreate(template="comp_cumcm", title="mcp cache"))
    db.execute("UPDATE workflows SET status='running' WHERE id=?", (workflow["id"],))
    workflow_run = db.create_workflow_run(workflow["id"], status="running")
    step_run = db.create_step_run(
        workflow_run["id"], "comp-code", workflow_step_id=workflow["steps"][2]["id"],
        status="running",
    )

    async def call(server: McpStdioServer, request_id: int, name: str, arguments: dict) -> str:
        response = await server.handle({
            "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        return response["result"]["content"][0]["text"]

    first = McpStdioServer(tmp_path, _policy(), workflow["id"], step_run["id"])
    assert "alpha" in await call(first, 1, "read_file", {"path": "code/replace.txt"})
    await call(
        first, 2, "replace_text",
        {"path": "code/replace.txt", "old": "alpha", "new": "beta"},
    )

    # A new SDK turn creates a fresh MCP process/server instance.
    resumed = McpStdioServer(tmp_path, _policy(), workflow["id"], step_run["id"])
    assert "beta" in await call(resumed, 1, "read_file", {"path": "code/replace.txt"})
@pytest.mark.asyncio
async def test_mcp_initialize_negotiates_client_protocol(tmp_path):
    server = McpStdioServer(tmp_path, _policy())
    response = await server.handle({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18"},
    })

    assert response["result"]["protocolVersion"] == "2025-06-18"


def test_mcp_wire_json_is_ascii_safe_for_windows_pipes(tmp_path: Path) -> None:
    """Chinese tool descriptions must not depend on the active code page."""
    server = McpStdioServer(tmp_path, _policy())
    schemas = [_mcp_schema(schema) for schema in server.tools.schemas()]
    payload = json.dumps({"result": {"tools": schemas}}, ensure_ascii=True, separators=(",", ":"))

    payload.encode("ascii")
    decoded = json.loads(payload)
    descriptions = [item["description"] for item in decoded["result"]["tools"]]
    assert any(any(ord(char) > 127 for char in description) for description in descriptions)


def test_mcp_wire_survives_lone_surrogate_in_model_tool_arguments() -> None:
    normalized = _replace_lone_surrogates({"content": "valid中文\udcadtext"})

    encoded = _wire_safe_json({"jsonrpc": "2.0", "id": 1, "result": normalized}).encode("ascii")

    assert b"\\ufffd" in encoded
    assert normalized["content"] == "valid中文�text"
