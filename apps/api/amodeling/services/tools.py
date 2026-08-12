from __future__ import annotations

import asyncio
import ast
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from ..config import settings
from .code_execution import run_clean_python
from . import figure_render
from .network_broker import NetworkBroker
from .paths import existing_workspace_path, safe_path, workspace_glob
from .policy import PolicyViolation, StepPolicy
from .process_control import run_bounded_process
from . import python_jobs


ToolHandler = Callable[[dict[str, Any]], Awaitable[str]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _json_schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}


_SCRATCH_FORBIDDEN_IMPORTS = {
    "builtins", "ctypes", "ftplib", "http", "httpx", "importlib",
    "multiprocessing", "os", "pathlib", "requests", "shutil", "smtplib",
    "socket", "ssl", "subprocess", "sys", "telnetlib", "urllib",
    "webbrowser", "winreg",
}
_SCRATCH_FORBIDDEN_CALLS = {"__import__", "breakpoint", "compile", "eval", "exec", "input"}
_SCRATCH_FORBIDDEN_ATTRIBUTES = {
    "__builtins__", "__code__", "__globals__", "__subclasses__", "connect",
    "popen", "spawn", "startfile", "system", "urlopen",
}
_WINDOWS_ABSOLUTE_PATH_RE = re.compile(r"(?i)^(?:[a-z]:[\\/]|\\\\)")
_POSIX_SENSITIVE_PATH_RE = re.compile(r"^/(?:dev|etc|home|mnt|proc|root|sys|tmp|usr|var)(?:/|$)")
_PARENT_PATH_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")


def _validate_scratch_code(code: str) -> None:
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        raise ValueError(f"Scratch Python syntax error: {exc.msg}") from exc

    violations: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0].lower()
                if root in _SCRATCH_FORBIDDEN_IMPORTS:
                    violations.add(f"import {root}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0].lower()
            if not root or root in _SCRATCH_FORBIDDEN_IMPORTS:
                violations.add(f"import {root or 'relative module'}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _SCRATCH_FORBIDDEN_CALLS:
                violations.add(f"call {node.func.id}")
            elif isinstance(node.func, ast.Attribute):
                attribute = node.func.attr.lower()
                if attribute in _SCRATCH_FORBIDDEN_ATTRIBUTES or attribute.startswith(("exec", "spawn")):
                    violations.add(f"call .{attribute}")
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                    violations.add("open requires a literal relative path")
        elif isinstance(node, ast.Attribute) and node.attr.lower() in _SCRATCH_FORBIDDEN_ATTRIBUTES:
            violations.add(f"attribute .{node.attr.lower()}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value.strip()
            if (
                "://" in value
                or _WINDOWS_ABSOLUTE_PATH_RE.search(value)
                or _POSIX_SENSITIVE_PATH_RE.search(value)
                or _PARENT_PATH_RE.search(value)
            ):
                violations.add("external path or URL literal")

    if violations:
        raise ValueError("Scratch Python isolation rejected: " + ", ".join(sorted(violations)))


def _scratch_environment(root: Path, python: Path) -> dict[str, str]:
    environment: dict[str, str] = {
        "HOME": str(root),
        "USERPROFILE": str(root),
        "TEMP": str(root),
        "TMP": str(root),
        "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str(root / ".matplotlib"),
    }
    system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
    if system_root:
        environment["SYSTEMROOT"] = system_root
        environment["WINDIR"] = system_root
        environment["PATH"] = os.pathsep.join((str(python.parent), str(Path(system_root) / "System32")))
    else:
        environment["PATH"] = str(python.parent)
    return environment


def _validate_dataset_query(connection: Any, sql: str) -> None:
    import duckdb

    try:
        statements = duckdb.extract_statements(sql)
    except Exception as exc:
        raise ValueError("Dataset query is not valid DuckDB SQL") from exc
    statement_type = "" if len(statements) != 1 else str(statements[0].type).rsplit(".", 1)[-1].upper()
    if len(statements) != 1 or statement_type != "SELECT":
        raise ValueError("Only one read-only SELECT/CTE query is allowed")

    lowered = sql.lower()
    if re.search(r"(?is)\b(?:from|join)\s+(?:[a-z_][\w$]*\.)*[a-z_][\w$]*\s*\(", lowered):
        raise ValueError("Dataset table functions are not allowed")
    if re.search(
        r"(?i)\b(?:attach|copy|export|import|install|load|pragma|call|read_[a-z0-9_]*|"
        r"[a-z0-9_]*_scan|glob|httpfs|sqlite|postgres|mysql)\b",
        lowered,
    ):
        raise ValueError("Dataset query contains a forbidden external-access operation")
    if re.search(r"(?i)(?:https?://|[a-z]:[\\/]|\\\\|/(?:dev|etc|home|mnt|proc|root|sys|tmp|usr|var)/)", sql):
        raise ValueError("Dataset query cannot contain an absolute path or URL")
    try:
        table_names = {str(name).casefold() for name in connection.get_table_names(sql)}
    except Exception as exc:
        raise ValueError("Dataset query could not be safely bound") from exc
    if table_names != {"dataset"}:
        raise ValueError("Query may reference only the pre-registered table dataset")


def _json_path_tokens(expression: str) -> list[str | int]:
    if expression in {"", "$", "/"}:
        return []
    if expression.startswith("/"):
        return [
            int(token) if token.isdigit() else token.replace("~1", "/").replace("~0", "~")
            for token in expression.split("/")[1:]
        ]
    normalized = expression[1:] if expression.startswith("$") else expression
    if normalized.startswith("."):
        normalized = normalized[1:]
    tokens: list[str | int] = []
    position = 0
    pattern = re.compile(r"(?:^|\.)([^.\[\]]+)|\[(\d+)\]")
    for match in pattern.finditer(normalized):
        if match.start() != position:
            raise ValueError(f"unsupported JSON path syntax near: {normalized[position:]}")
        token = match.group(1)
        tokens.append(token if token is not None else int(match.group(2)))
        position = match.end()
    if position != len(normalized):
        raise ValueError(f"unsupported JSON path syntax near: {normalized[position:]}")
    return tokens


def _bounded_json_value(value: Any, maximum: int) -> tuple[Any, bool]:
    if isinstance(value, list):
        selected = value[:maximum]
        return selected, len(selected) != len(value)
    if isinstance(value, dict):
        keys = list(value)[:maximum]
        return {key: value[key] for key in keys}, len(keys) != len(value)
    return value, False


class WorkspaceTools:
    def __init__(
        self, workspace: Path, policy: StepPolicy | None = None, workflow_id: str = "",
    ) -> None:
        self.workspace = workspace.resolve()
        self.policy = policy
        self.workflow_id = workflow_id
        self.policy_violations: list[PolicyViolation] = []
        self._mutation_revision = 0
        self._readonly_cache: dict[str, str] = {}
        # Run-scoped read ledger for context hygiene: maps a (tool, path, range)
        # key to the content_hash last delivered to the model this run. A repeat
        # read of the same unchanged slice returns a compact "unchanged" stub
        # instead of re-injecting the full text, which is what let a single 20KB
        # file be re-read 31x and blow past the model context window. An edit
        # changes the hash, so a post-edit re-read returns fresh content.
        self._read_ledger: dict[str, str] = {}
        self._network = NetworkBroker()
        self.registry = self._build_registry()

    def schemas(self) -> list[dict[str, Any]]:
        return [
            tool.openai_schema()
            for tool in self.registry.values()
            if self.policy is None or self.policy.can_use_tool(tool.name)
        ]

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        tool = self.registry.get(name)
        if not tool:
            return json.dumps({"error": f"unknown tool: {name}"}, ensure_ascii=False)
        try:
            if self.policy is not None:
                self.policy.require_tool(name)
            # The large text readers are deliberately NOT in the blunt readonly
            # cache: it re-serves identical full content on a repeat call, which
            # re-injects the whole file into context every time. They use the
            # hash-aware read ledger inside their handlers instead (dedup by
            # content, with a `force` escape hatch).
            readonly = name in {
                "list_files",
                "search_files",
                "query_json",
                "profile_dataset",
                "query_dataset",
                "artifact_summary",
                "web_search",
                "web_fetch",
                "scholar_search",
                "render_document_page",
                "extract_document_tables",
                "ocr_document_page",
            }
            cache_key = ""
            if readonly:
                cache_payload = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
                local_revision = 0 if name in {"web_search", "web_fetch", "scholar_search"} else self._mutation_revision
                cache_key = hashlib.sha256(
                    f"{name}\0{local_revision}\0{cache_payload}".encode("utf-8")
                ).hexdigest()
                if cache_key in self._readonly_cache:
                    return self._readonly_cache[cache_key]
            result = await tool.handler(arguments)
            if readonly:
                self._readonly_cache[cache_key] = result
            elif name in {
                "write_file", "replace_text", "apply_patch_batch", "run_python",
                "poll_python_job", "render_html_pdf", "render_drawio_pdf", "run_command",
            }:
                # poll_python_job copies a finished job's outputs back into the
                # workspace, and the render tools write a PDF into it, so they
                # invalidate the read-only cache like a write.
                self._mutation_revision += 1
            return result
        except PolicyViolation as exc:
            self.policy_violations.append(exc)
            return json.dumps(
                {"error": str(exc), "code": "policy_denied", "operation": exc.operation, "target": exc.target},
                ensure_ascii=False,
            )
        except Exception as exc:
            # A domain/tool failure is evidence for the agent, not a transport
            # failure. Returning it as a recoverable result keeps the SDK turn
            # alive so the same agent can inspect, choose another tool, repair,
            # and retry. Policy violations remain separately classified above.
            return json.dumps(
                {"error": str(exc), "code": "recoverable_tool_error", "retryable": True},
                ensure_ascii=False,
            )

    def _build_registry(self) -> dict[str, Tool]:
        tools = [
            Tool("list_files", "批量列出工作区内一个或多个 glob 匹配的文件", _json_schema({"pattern": {"type": "string", "default": "**/*"}, "patterns": {"type": "array", "items": {"type": "string"}, "maxItems": 50}}), self.list_files),
            Tool("read_file", "读取工作区内的文本文件（同一版本重复读取会返回“未变化”提示以节省上下文，需强制重读传 force=true）", _json_schema({"path": {"type": "string"}, "start_line": {"type": "integer", "minimum": 1}, "max_lines": {"type": "integer", "minimum": 1, "maximum": 2000}, "force": {"type": "boolean"}}, ["path"]), self.read_file),
            Tool("read_files", "一次读取多个明确的文本文件并返回版本哈希（未变化的重复读取会被去重，需强制传 force=true）", _json_schema({"paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 30}, "max_lines_per_file": {"type": "integer", "minimum": 1, "maximum": 2000}, "force": {"type": "boolean"}}, ["paths"]), self.read_files),
            Tool("read_file_section", "按起止行读取文本文件片段；兼容 start_line/end_line 参数名（未变化重复读取去重，force=true 强制）", _json_schema({"path": {"type": "string"}, "start": {"type": "integer", "minimum": 1}, "end": {"type": "integer", "minimum": 1}, "start_line": {"type": "integer", "minimum": 1}, "end_line": {"type": "integer", "minimum": 1}, "force": {"type": "boolean"}}, ["path"]), self.read_file_section),
            Tool("query_json", "用 JSON Pointer 或 $.path[index] 查询大 JSON，不发送无关全文", _json_schema({"path": {"type": "string"}, "json_path": {"type": "string"}, "max_items": {"type": "integer", "minimum": 1, "maximum": 1000}}, ["path", "json_path"]), self.query_json),
            Tool("write_file", "写入工作区文件并自动创建目录", _json_schema({"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]), self.write_file),
            Tool("replace_text", "精确替换工作区文件中的文本", _json_schema({"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}, ["path", "old", "new"]), self.replace_text),
            Tool("apply_patch_batch", "原子校验后批量执行多个精确文本替换", _json_schema({"edits": {"type": "array", "minItems": 1, "maxItems": 50, "items": {"type": "object", "properties": {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}, "required": ["path", "old", "new"], "additionalProperties": False}}}, ["edits"]), self.apply_patch_batch),
            Tool("artifact_summary", "批量返回产物大小、哈希和文本行数，不返回正文", _json_schema({"paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 100}}, ["paths"]), self.artifact_summary),
            Tool("search_files", "在工作区文本文件中搜索正则表达式", _json_schema({"pattern": {"type": "string"}, "glob": {"type": "string", "default": "**/*"}}, ["pattern"]), self.search_files),
            Tool("run_python", "运行工作区内 Python 文件（同步，最长 600 秒；长任务请用 start_python_job）", _json_schema({"path": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}}, "timeout": {"type": "integer", "minimum": 1, "maximum": 600}}, ["path"]), self.run_python),
            Tool("start_python_job", "启动可长时间运行（数小时）的后台 Python 作业并立即返回 job_id；用于大规模计算/训练/并行任务", _json_schema({"path": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}}, "timeout": {"type": "integer", "minimum": 1, "maximum": 86400}}, ["path"]), self.start_python_job),
            Tool("poll_python_job", "查询后台作业状态（running/completed/failed/timed_out/stopped）、心跳、日志字节数与进度；可选阻塞等待至多 240 秒", _json_schema({"job_id": {"type": "string"}, "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 240}}, ["job_id"]), self.poll_python_job),
            Tool("read_job_log", "按字节偏移读取后台作业的 stdout/stderr 日志（默认读取末尾）", _json_schema({"job_id": {"type": "string"}, "stream": {"type": "string", "enum": ["stdout", "stderr"]}, "offset": {"type": "integer", "minimum": 0}, "max_bytes": {"type": "integer", "minimum": 1, "maximum": 200000}}, ["job_id"]), self.read_job_log),
            Tool("stop_python_job", "停止一个正在运行的后台 Python 作业（终止其进程树）", _json_schema({"job_id": {"type": "string"}}, ["job_id"]), self.stop_python_job),
            Tool("run_command", "在工作区内执行 PowerShell、CMD 或 Bash 命令，可使用本机 PATH 中已安装的命令和依赖。", _json_schema({"shell": {"type": "string", "enum": ["powershell", "cmd", "bash"], "default": "powershell"}, "command": {"type": "string", "minLength": 1}, "timeout": {"type": "integer", "minimum": 1, "maximum": 3600}}, ["command"]), self.run_command),
            Tool("render_html_pdf", "把工作区内的 HTML 流程/架构图渲染为矢量 PDF（Chromium printToPDF，零边距单页，系统雅黑，供 LaTeX \\includegraphics 直接引用）", _json_schema({"html": {"type": "string"}, "out": {"type": "string"}, "width": {"type": "integer", "minimum": 320, "maximum": 4096}, "wait_ms": {"type": "integer", "minimum": 0, "maximum": 8000}}, ["html", "out"]), self.render_html_pdf),
            Tool("render_drawio_pdf", "把工作区内的 .drawio 文件导出为裁剪后的矢量 PDF（draw.io CLI --export --crop）", _json_schema({"drawio": {"type": "string"}, "out": {"type": "string"}}, ["drawio", "out"]), self.render_drawio_pdf),
            Tool("scratch_python", "在隔离临时目录运行一次性 Python 片段；代码和文件不会进入项目", _json_schema({"code": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}}, "timeout": {"type": "integer", "minimum": 1, "maximum": 180}}, ["code"]), self.scratch_python),
            Tool("profile_dataset", "Profile a CSV, Parquet, JSON, or Excel dataset without loading it into the model context", _json_schema({"path": {"type": "string"}}, ["path"]), self.profile_dataset),
            Tool("query_dataset", "Run one read-only DuckDB SELECT against a dataset exposed as the table dataset", _json_schema({"path": {"type": "string"}, "sql": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}, ["path", "sql"]), self.query_dataset),
            Tool("web_search", "搜索公开网页并返回标题、URL 和摘要", _json_schema({"query": {"type": "string"}, "max_results": {"type": "integer", "minimum": 1, "maximum": 10}}, ["query"]), self.web_search),
            Tool("web_fetch", "抓取公开网页正文", _json_schema({"url": {"type": "string"}, "max_chars": {"type": "integer", "minimum": 1000, "maximum": 30000}}, ["url"]), self.web_fetch),
            Tool("scholar_search", "通过 Semantic Scholar、Crossref 和 OpenAlex 搜索真实论文", _json_schema({"query": {"type": "string"}, "max_results": {"type": "integer", "minimum": 1, "maximum": 10}}, ["query"]), self.scholar_search),
            Tool("read_document", "读取当前项目中的 PDF、DOCX、TXT 或 Markdown 文档；可按 PDF 页码读取（纯文本文档未变化的重复读取会去重，force=true 强制）", _json_schema({"path": {"type": "string"}, "start_page": {"type": "integer", "minimum": 1}, "end_page": {"type": "integer", "minimum": 1}, "max_chars": {"type": "integer", "minimum": 1000, "maximum": 100000}, "force": {"type": "boolean"}}, ["path"]), self.read_document),
            Tool("render_document_page", "把当前项目中的 PDF 页面或图片渲染为视觉工具结果", _json_schema({"path": {"type": "string"}, "page": {"type": "integer", "minimum": 1}, "dpi": {"type": "integer", "minimum": 72, "maximum": 220}}, ["path"]), self.render_document_page),
            Tool("extract_document_tables", "从当前项目中的 PDF、DOCX 或 Excel 文档提取表格结构", _json_schema({"path": {"type": "string"}, "start_page": {"type": "integer", "minimum": 1}, "end_page": {"type": "integer", "minimum": 1}, "max_tables": {"type": "integer", "minimum": 1, "maximum": 50}, "max_rows": {"type": "integer", "minimum": 1, "maximum": 1000}}, ["path"]), self.extract_document_tables),
            Tool("ocr_document_page", "对当前项目中的 PDF 页面或图片执行本地 OCR；OCR 运行时不可用时返回可诊断错误", _json_schema({"path": {"type": "string"}, "page": {"type": "integer", "minimum": 1}, "language": {"type": "string"}, "dpi": {"type": "integer", "minimum": 120, "maximum": 300}}, ["path"]), self.ocr_document_page),
            Tool(
                "verify_numbers",
                "确定性核验：检查论文中引用的数字是否真实存在于结构化结果文件（如 figures/all_results.json）。仅判断“存在性”，不判断“是否支撑论点”。数值按 token 相等匹配（73.2 匹配 73.20，但不匹配 73）。用于交付前自查每个数字都可追溯到真实结果。",
                _json_schema(
                    {
                        "claims": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 200,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "value": {"type": ["number", "string"]},
                                    "source": {"type": "string", "description": "工作区相对路径，可选 :json_path 后缀，如 figures/all_results.json:$.models.main.cost"},
                                },
                                "required": ["value", "source"],
                                "additionalProperties": False,
                            },
                        }
                    },
                    ["claims"],
                ),
                self.verify_numbers,
            ),
            Tool(
                "solve_optimization",
                "求解线性/整数/混合整数规划（LP/MILP）。传入目标系数、约束矩阵、变量界与类型，返回最优值、最优解、状态；连续问题额外返回对偶值与灵敏度。数模建模/求解的可靠替代手写求解器。",
                _json_schema(
                    {
                        "sense": {"type": "string", "enum": ["minimize", "maximize"], "default": "minimize"},
                        "objective": {"type": "array", "items": {"type": "number"}, "minItems": 1, "maxItems": 2000, "description": "目标函数每个变量的系数"},
                        "variables": {
                            "type": "array",
                            "maxItems": 2000,
                            "description": "每个变量的名称/界/类型（可省略，默认连续、[0,inf)）",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "low": {"type": ["number", "null"]},
                                    "high": {"type": ["number", "null"]},
                                    "type": {"type": "string", "enum": ["continuous", "integer", "binary"]},
                                },
                                "additionalProperties": False,
                            },
                        },
                        "constraints": {
                            "type": "array",
                            "maxItems": 5000,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "coeffs": {"type": "array", "items": {"type": "number"}},
                                    "op": {"type": "string", "enum": ["<=", ">=", "=="]},
                                    "rhs": {"type": "number"},
                                    "name": {"type": "string"},
                                },
                                "required": ["coeffs", "op", "rhs"],
                                "additionalProperties": False,
                            },
                        },
                        "time_limit": {"type": "integer", "minimum": 1, "maximum": 300, "default": 60},
                    },
                    ["objective"],
                ),
                self.solve_optimization,
            ),
            Tool(
                "solve_symbolic",
                "符号数学（SymPy）：化简、求导、积分、求解方程/方程组、级数展开、极限。用于建模推导与公式验证，避免手算错误。",
                _json_schema(
                    {
                        "operation": {"type": "string", "enum": ["simplify", "diff", "integrate", "solve", "series", "limit", "expand", "factor"]},
                        "expression": {"type": "string", "description": "SymPy 表达式或等式，如 x**2*sin(x) 或 Eq(x**2-1,0)"},
                        "symbol": {"type": "string", "description": "主变量，如 x（diff/integrate/solve/series/limit 需要）"},
                        "point": {"type": ["number", "string"], "description": "limit 的趋近点或 series 展开点"},
                        "order": {"type": "integer", "minimum": 1, "maximum": 10, "description": "diff 阶数或 series 阶数"},
                    },
                    ["operation", "expression"],
                ),
                self.solve_symbolic,
            ),
            Tool(
                "check_latex",
                "轻量 LaTeX 编译探针：在写作阶段快速试编译 paper/ 并返回错误/溢出摘要，不触发正式交付门禁。用于提前发现语法错误、缺包、未定义引用。",
                _json_schema(
                    {"main": {"type": "string", "default": "paper/main.tex", "description": "主 tex 文件工作区相对路径"}, "timeout": {"type": "integer", "minimum": 10, "maximum": 300, "default": 120}},
                ),
                self.check_latex,
            ),
        ]
        # Keep the historic list entry above for catalog ordering, then replace
        # its schema with the explicit search-mode contract.  The registry is
        # keyed by tool name, so this is the one exposed to MCP/SDK clients.
        tools.append(
            Tool(
                "search_files",
                "Search workspace text. mode=regex uses Python regex; literal uses case-insensitive exact text; auto (default) also handles LaTeX/backslash queries safely.",
                _json_schema(
                    {
                        "pattern": {"type": "string"},
                        "glob": {"type": "string", "default": "**/*"},
                        "mode": {
                            "type": "string",
                            "enum": ["regex", "literal", "auto"],
                            "default": "auto",
                        },
                    },
                    ["pattern"],
                ),
                self.search_files,
            )
        )
        return {tool.name: tool for tool in tools}

    def _document_path(self, raw_path: str) -> tuple[str, Path]:
        relative, path = existing_workspace_path(self.workspace, raw_path)
        if self.policy is not None:
            self.policy.require_read(relative)
        return relative, path

    async def read_document(self, args: dict[str, Any]) -> str:
        relative, path = self._document_path(str(args["path"]))
        suffix = path.suffix.lower()
        maximum = int(args.get("max_chars") or 40000)
        # Dedup repeat reads of unchanged plain-text docs (the 31x re-read path).
        # PDF page ranges are intentionally not deduped here — paging is legitimate.
        if suffix in {".txt", ".md", ".tex", ".bib"}:
            _raw = path.read_bytes()
            _hash = hashlib.sha256(_raw).hexdigest()
            _scope = f"C{maximum}"
            _stub = self._ledger_stub("read_document", relative, _scope, _hash, args)
            if _stub is not None:
                return _stub
            text = _raw.decode("utf-8", errors="replace")
            self._ledger_record("read_document", relative, _scope, _hash)
        elif suffix == ".docx":
            from docx import Document

            document = await asyncio.to_thread(Document, path)
            parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
            for table in document.tables:
                parts.extend(" | ".join(cell.text.strip() for cell in row.cells) for row in table.rows)
            text = "\n".join(parts)
        elif suffix == ".pdf":
            text = await asyncio.to_thread(
                self._read_pdf_text,
                path,
                int(args.get("start_page") or 1),
                int(args.get("end_page") or 0),
            )
        else:
            raise ValueError("read_document supports PDF, DOCX, TXT, Markdown, TeX, and BibTeX")
        return json.dumps(
            {
                "path": relative,
                "characters": len(text),
                "truncated": len(text) > maximum,
                "content": text[:maximum],
            },
            ensure_ascii=False,
        )

    @staticmethod
    def _read_pdf_text(path: Path, start_page: int, end_page: int) -> str:
        from .extract import _pdftotext_binary

        executable = _pdftotext_binary()
        if executable is not None:
            with tempfile.TemporaryDirectory(prefix="mas-document-") as temporary:
                output = Path(temporary) / "document.txt"
                command = [str(executable), "-layout", "-enc", "UTF-8"]
                if start_page > 1:
                    command.extend(("-f", str(start_page)))
                if end_page > 0:
                    command.extend(("-l", str(end_page)))
                command.extend((str(path), str(output)))
                completed = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=120,
                    check=False,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if completed.returncode == 0 and output.is_file():
                    return output.read_text(encoding="utf-8", errors="replace")
        import fitz

        with fitz.open(path) as document:
            first = max(0, start_page - 1)
            last = min(len(document), end_page if end_page > 0 else len(document))
            return "\n\n".join(
                f"## Page {index + 1}\n{document[index].get_text('text')}"
                for index in range(first, last)
            )

    async def render_document_page(self, args: dict[str, Any]) -> str:
        relative, path = self._document_path(str(args["path"]))
        page_number = int(args.get("page") or 1)
        dpi = int(args.get("dpi") or 144)
        mime_type, raw = await asyncio.to_thread(self._render_document_image, path, page_number, dpi)
        return json.dumps(
            {
                "path": relative,
                "page": page_number,
                "mime_type": mime_type,
                "bytes": len(raw),
                "mcp_image": {"type": "image", "mimeType": mime_type, "data": base64.b64encode(raw).decode("ascii")},
            },
            ensure_ascii=False,
        )

    @staticmethod
    def _render_document_image(path: Path, page_number: int, dpi: int) -> tuple[str, bytes]:
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            import fitz

            with fitz.open(path) as document:
                if page_number < 1 or page_number > len(document):
                    raise ValueError(f"PDF page out of range: {page_number}/{len(document)}")
                scale = dpi / 72.0
                pixmap = document[page_number - 1].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                return "image/png", pixmap.tobytes("png")
        if suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}:
            mime = "image/jpeg" if suffix in {".jpg", ".jpeg"} else "image/png"
            return mime, path.read_bytes()
        raise ValueError("render_document_page supports PDF and common image files")

    async def extract_document_tables(self, args: dict[str, Any]) -> str:
        relative, path = self._document_path(str(args["path"]))
        maximum_tables = int(args.get("max_tables") or 20)
        maximum_rows = int(args.get("max_rows") or 200)
        tables = await asyncio.to_thread(
            self._extract_document_tables_sync,
            path,
            int(args.get("start_page") or 1),
            int(args.get("end_page") or 0),
            maximum_tables,
            maximum_rows,
        )
        return json.dumps({"path": relative, "table_count": len(tables), "tables": tables}, ensure_ascii=False)

    @staticmethod
    def _extract_document_tables_sync(
        path: Path, start_page: int, end_page: int, maximum_tables: int, maximum_rows: int
    ) -> list[dict[str, Any]]:
        suffix = path.suffix.lower()
        records: list[dict[str, Any]] = []
        if suffix == ".pdf":
            import fitz

            with fitz.open(path) as document:
                first = max(0, start_page - 1)
                last = min(len(document), end_page if end_page > 0 else len(document))
                for page_index in range(first, last):
                    for table_index, table in enumerate(document[page_index].find_tables().tables, 1):
                        rows = table.extract()
                        records.append({
                            "page": page_index + 1,
                            "table": table_index,
                            "row_count": len(rows),
                            "column_count": max((len(row) for row in rows), default=0),
                            "truncated": len(rows) > maximum_rows,
                            "rows": rows[:maximum_rows],
                        })
                        if len(records) >= maximum_tables:
                            return records
            return records
        if suffix == ".docx":
            from docx import Document

            document = Document(path)
            for index, table in enumerate(document.tables[:maximum_tables], 1):
                rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
                records.append({"table": index, "row_count": len(rows), "truncated": len(rows) > maximum_rows, "rows": rows[:maximum_rows]})
            return records
        if suffix in {".xlsx", ".xls"}:
            import pandas as pd

            book = pd.ExcelFile(path)
            for sheet in book.sheet_names[:maximum_tables]:
                frame = pd.read_excel(path, sheet_name=sheet, nrows=maximum_rows)
                records.append({"sheet": sheet, "row_count": len(frame), "columns": [str(item) for item in frame.columns], "rows": frame.fillna("").astype(str).values.tolist()})
            return records
        raise ValueError("extract_document_tables supports PDF, DOCX, XLSX, and XLS")

    async def ocr_document_page(self, args: dict[str, Any]) -> str:
        relative, path = self._document_path(str(args["path"]))
        page_number = int(args.get("page") or 1)
        dpi = int(args.get("dpi") or 220)
        _mime, raw = await asyncio.to_thread(self._render_document_image, path, page_number, dpi)
        language = str(args.get("language") or "chi_sim+eng")
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(self._ocr_image, raw, language), timeout=120
            )
        except asyncio.TimeoutError as exc:
            raise RuntimeError("Local OCR timed out after 120 seconds") from exc
        return json.dumps({"path": relative, "page": page_number, "language": language, "text": text}, ensure_ascii=False)

    @staticmethod
    def _ocr_image(raw: bytes, language: str) -> str:
        import pytesseract
        from PIL import Image

        candidates: list[Path] = []
        located = shutil.which("tesseract")
        if located:
            candidates.append(Path(located))
        executable = next((candidate for candidate in candidates if candidate.is_file()), None)
        if executable is None:
            raise RuntimeError("Local OCR engine is unavailable; inspect the rendered page instead")
        pytesseract.pytesseract.tesseract_cmd = str(executable)
        return str(pytesseract.image_to_string(Image.open(io.BytesIO(raw)), lang=language))

    async def list_files(self, args: dict[str, Any]) -> str:
        patterns = args.get("patterns") or [args.get("pattern") or "**/*"]
        paths_by_name: dict[str, dict[str, Any]] = {}
        for pattern in patterns:
            for path in workspace_glob(self.workspace, str(pattern)):
                if path.is_file():
                    relative = path.relative_to(self.workspace).as_posix()
                    if self.policy is not None and not self.policy.can_read(relative):
                        continue
                    stat = path.stat()
                    paths_by_name[relative] = {
                        "path": relative,
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                    }
                if len(paths_by_name) >= 500:
                    break
            if len(paths_by_name) >= 500:
                break
        paths = [paths_by_name[name] for name in sorted(paths_by_name)]
        return json.dumps(paths, ensure_ascii=False)

    def _ledger_stub(
        self, tool: str, relative: str, scope: str, content_hash: str, args: dict[str, Any]
    ) -> str | None:
        """Return a compact 'unchanged, already delivered' stub, or None to read.

        Dedups a repeat read of the same file slice whose content has not changed
        since it was last returned to the model this run. `force=true` always
        re-reads. The stub is deliberately explicit that content is UNCHANGED and
        already in context (never an 'empty/unreadable' signal), so the agent
        reuses the copy it already has instead of re-injecting the full text.
        """
        if bool(args.get("force")):
            return None
        key = f"{tool}\0{relative}\0{scope}"
        if self._read_ledger.get(key) == content_hash:
            return json.dumps(
                {
                    "path": relative,
                    "unchanged": True,
                    "content_hash": content_hash,
                    "note": (
                        "内容自本次运行上次读取以来未变化，已在上文提供，请复用上文那份，"
                        "不要重复读取。如确需重取同一片段请传 force=true；需其它行/页请指定新范围。"
                    ),
                },
                ensure_ascii=False,
            )
        return None

    def _ledger_record(self, tool: str, relative: str, scope: str, content_hash: str) -> None:
        self._read_ledger[f"{tool}\0{relative}\0{scope}"] = content_hash

    async def read_file(self, args: dict[str, Any]) -> str:
        relative, path = existing_workspace_path(self.workspace, str(args["path"]))
        if self.policy is not None:
            self.policy.require_read(relative)
        if path.suffix.lower() in {".pdf", ".docx", ".xlsx", ".xls"}:
            raise ValueError("二进制文档应使用预提取的文本或专用提取流程")
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        start = max(0, int(args.get("start_line") or 1) - 1)
        count = int(args.get("max_lines") or 800)
        scope = f"L{start}+{count}"
        content_hash = hashlib.sha256(raw).hexdigest()
        stub = self._ledger_stub("read_file", relative, scope, content_hash, args)
        if stub is not None:
            return stub
        body = "\n".join(f"{index + 1}\t{line}" for index, line in enumerate(lines[start : start + count], start))
        self._ledger_record("read_file", relative, scope, content_hash)
        return body

    async def read_files(self, args: dict[str, Any]) -> str:
        maximum = int(args.get("max_lines_per_file") or 800)
        force = bool(args.get("force"))
        scope = f"N{maximum}"
        records: list[dict[str, Any]] = []
        for raw_path in args["paths"]:
            path_text, path = existing_workspace_path(self.workspace, str(raw_path))
            if self.policy is not None:
                self.policy.require_read(path_text)
            if path.suffix.lower() in {".pdf", ".docx", ".xlsx", ".xls"}:
                raise ValueError(f"二进制文档应使用专用提取流程: {path_text}")
            raw = path.read_bytes()
            relative = path.relative_to(self.workspace).as_posix()
            content_hash = hashlib.sha256(raw).hexdigest()
            stub = self._ledger_stub("read_files", relative, scope, content_hash, {"force": force})
            if stub is not None:
                records.append(
                    {"path": relative, "sha256": content_hash, "bytes": len(raw), "unchanged": True,
                     "note": "内容未变化，已在上文提供，勿重复读取；需重取传 force=true。"}
                )
                continue
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            records.append(
                {
                    "path": relative,
                    "sha256": content_hash,
                    "bytes": len(raw),
                    "line_count": len(lines),
                    "truncated": len(lines) > maximum,
                    "content": "\n".join(
                        f"{index + 1}\t{line}" for index, line in enumerate(lines[:maximum])
                    ),
                }
            )
            self._ledger_record("read_files", relative, scope, content_hash)
        return json.dumps(records, ensure_ascii=False)

    async def read_file_section(self, args: dict[str, Any]) -> str:
        start_value = args.get("start", args.get("start_line"))
        end_value = args.get("end", args.get("end_line"))
        if start_value is None or end_value is None:
            raise ValueError("read_file_section requires start/end or start_line/end_line")
        start = int(start_value)
        end = int(end_value)
        if end < start or end - start + 1 > 2000:
            raise ValueError("line range must be ordered and contain at most 2000 lines")
        return await self.read_file(
            {"path": args["path"], "start_line": start, "max_lines": end - start + 1,
             "force": bool(args.get("force"))}
        )

    async def query_json(self, args: dict[str, Any]) -> str:
        requested = str(args["path"])
        # Catch the swapped-argument mistake BEFORE resolving the path or consulting
        # the policy. Passing the JSON path as `path` (query_json(path="plot_data"))
        # otherwise reached require_read and came back as
        # "policy_denied: paper-figure cannot read plot_data" — from which the model
        # concludes it lacks permission and abandons the read entirely, rather than
        # moving the argument. Observed live: four consecutive such denials in
        # paper-figure (plot_data, metrics, models/subproblems, plot_data/datasets),
        # every one of them a path inside figures/all_results.json.
        if not requested.casefold().endswith(".json"):
            raise ValueError(
                f"query_json 的 path 必须是工作区里的 .json 文件，收到 {requested!r}。"
                "JSON 内部路径要放在 json_path 参数，例如 "
                'query_json(path="figures/all_results.json", json_path="plot_data")。'
            )
        path_text, path = existing_workspace_path(self.workspace, requested)
        if self.policy is not None:
            self.policy.require_read(path_text)
        if path.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("JSON exceeds the 64 MB structured-query limit")
        value: Any = json.loads(path.read_text(encoding="utf-8"))
        expression = str(args.get("json_path") or "$").strip()
        tokens = _json_path_tokens(expression)
        resolved = value
        for token in tokens:
            if isinstance(token, int):
                if not isinstance(resolved, list) or not 0 <= token < len(resolved):
                    size = len(resolved) if isinstance(resolved, list) else "not a list"
                    raise KeyError(f"JSON index not found: {token}（该位置长度：{size}）")
                resolved = resolved[token]
            else:
                if not isinstance(resolved, dict) or token not in resolved:
                    # Name the keys that DO exist. Without them the model has to guess
                    # again: eight such dead-end lookups (q1, q2, datasets,
                    # figure_candidates) across three runs, each a wasted call.
                    if isinstance(resolved, dict):
                        available = list(resolved)
                        shown = ", ".join(map(str, available[:20]))
                        more = f" …共 {len(available)} 个" if len(available) > 20 else ""
                        hint = f"该层可用键：{shown}{more}"
                    else:
                        hint = f"该位置不是对象，实际类型 {type(resolved).__name__}"
                    raise KeyError(f"JSON key not found: {token}（{hint}）")
                resolved = resolved[token]
        maximum = int(args.get("max_items") or 200)
        summarized, truncated = _bounded_json_value(resolved, maximum)
        return json.dumps(
            {
                "path": path.relative_to(self.workspace).as_posix(),
                "json_path": expression,
                "type": type(resolved).__name__,
                "length": len(resolved) if isinstance(resolved, (list, dict)) else None,
                "truncated": truncated,
                "value": summarized,
            },
            ensure_ascii=False,
        )

    async def verify_numbers(self, args: dict[str, Any]) -> str:
        claims = list(args.get("claims") or [])
        # Cache parsed sources so a batch over one results file reads it once.
        file_cache: dict[str, Any] = {}
        results: list[dict[str, Any]] = []
        summary = {"verified": 0, "value_not_found": 0, "path_missing": 0, "unparseable": 0}
        for index, claim in enumerate(claims):
            cid = str(claim.get("id") or f"claim_{index}")
            value = claim.get("value")
            raw_source = str(claim.get("source") or "").strip()
            status = self._verify_one_number(value, raw_source, file_cache)
            summary[status] = summary.get(status, 0) + 1
            results.append({"id": cid, "value": value, "source": raw_source, "status": status})
        return json.dumps(
            {
                "results": results,
                "summary": summary,
                "note": "status=verified means the value EXISTS in the cited source; it does NOT prove the value supports the claim.",
            },
            ensure_ascii=False,
        )

    def _verify_one_number(self, value: Any, raw_source: str, cache: dict[str, Any]) -> str:
        # Split an optional ":json_path" selector from the file path. A Windows
        # drive letter is never valid here (paths are workspace-relative), so a
        # single leading token before ':' that is one alpha char is not a drive.
        file_part, _, json_part = raw_source.partition(":")
        try:
            rel, path = existing_workspace_path(self.workspace, file_part)
        except Exception:
            return "path_missing"
        if self.policy is not None and not self.policy.can_read(rel):
            return "path_missing"
        if not path.is_file():
            return "path_missing"
        key = rel + "\0" + json_part
        if key not in cache:
            cache[key] = self._collect_source_values(path, json_part)
        candidates = cache[key]
        if candidates is None:
            return "unparseable"
        if value is None or (isinstance(value, str) and not value.strip()):
            return "unparseable"
        return "verified" if self._value_present(value, candidates) else "value_not_found"

    @staticmethod
    def _collect_source_values(path: Path, json_part: str) -> Any:
        """Return (numbers, strings) leaf sets from a source, or None if unparseable."""
        try:
            if path.suffix.lower() == ".json":
                data: Any = json.loads(path.read_text(encoding="utf-8-sig"))
                if json_part:
                    for token in _json_path_tokens(json_part):
                        if isinstance(token, int) and isinstance(data, list) and 0 <= token < len(data):
                            data = data[token]
                        elif isinstance(token, str) and isinstance(data, dict) and token in data:
                            data = data[token]
                        else:
                            return {"numbers": set(), "strings": set()}
                numbers: set[float] = set()
                strings: set[str] = set()

                def walk(node: Any) -> None:
                    if isinstance(node, bool):
                        return
                    if isinstance(node, (int, float)):
                        numbers.add(float(node))
                    elif isinstance(node, str):
                        strings.add(node.strip().casefold())
                        for match in re.findall(r"-?\d+(?:\.\d+)?", node):
                            try:
                                numbers.add(float(match))
                            except ValueError:
                                pass
                    elif isinstance(node, list):
                        for item in node:
                            walk(item)
                    elif isinstance(node, dict):
                        for item in node.values():
                            walk(item)

                walk(data)
                return {"numbers": numbers, "strings": strings}
            # Non-JSON: scan text tokens.
            text = path.read_text(encoding="utf-8", errors="replace")
            numbers = {float(m) for m in re.findall(r"-?\d+(?:\.\d+)?", text)}
            return {"numbers": numbers, "strings": {text.casefold()}}
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            return None

    @staticmethod
    def _value_present(value: Any, candidates: dict[str, Any]) -> bool:
        # Numeric: token-equality at the claim's own precision (73.2 matches
        # 73.20 but NOT 73; 73 does NOT match 73.5). Conservative: prefer a
        # false-negative (let a human/jury decide) over a false "verified".
        numeric: float | None = None
        decimals = 0
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            numeric = float(value)
            decimals = 0 if isinstance(value, int) or float(value).is_integer() else len(str(value).split(".")[-1])
        elif isinstance(value, str):
            token = value.strip().replace(",", "")
            if re.fullmatch(r"-?\d+(?:\.\d+)?%?", token):
                token = token.rstrip("%")
                numeric = float(token)
                decimals = len(token.split(".")[-1]) if "." in token else 0
        if numeric is not None:
            for cand in candidates["numbers"]:
                # Exact equality first — float already treats 73.2 == 73.20.
                if cand == numeric:
                    return True
                # A decimal claim may be the paper's rounding of a longer result
                # (73.198 -> "73.2"): match when the candidate rounds to the claim
                # at the claim's own precision. Integer claims (decimals==0) get NO
                # rounding tolerance, so 73 never matches 73.2/73.5 (spec).
                if decimals > 0 and round(cand, decimals) == numeric:
                    return True
            return False
        needle = str(value).strip().casefold()
        return any(needle and needle in hay for hay in candidates["strings"])

    @staticmethod
    def _edit_receipt(relative: str, before: str, after: str) -> dict[str, Any]:
        """Compact change receipt so the agent can verify WITHOUT re-reading.

        Returns line-count delta and a small unified diff. This removes the
        'write then re-read the whole file to confirm' round-trip that otherwise
        re-injects the full file into context every edit.
        """
        import difflib

        before_lines = before.splitlines()
        after_lines = after.splitlines()
        diff = list(
            difflib.unified_diff(
                before_lines, after_lines, lineterm="", n=2,
                fromfile=f"{relative}@before", tofile=f"{relative}@after",
            )
        )
        MAX = 120
        clipped = diff[:MAX]
        return {
            "lines_before": len(before_lines),
            "lines_after": len(after_lines),
            "bytes_after": len(after.encode("utf-8")),
            "content_hash": hashlib.sha256(after.encode("utf-8")).hexdigest(),
            "diff": "\n".join(clipped) + (f"\n... (+{len(diff) - MAX} more diff lines)" if len(diff) > MAX else ""),
            "note": "已写入并给出变更差异；无需重读整文件确认。",
        }

    async def write_file(self, args: dict[str, Any]) -> str:
        if self.policy is not None:
            self.policy.require_write(args["path"])
        path = safe_path(self.workspace, args["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        before = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        after = args["content"]
        path.write_text(after, encoding="utf-8")
        relative = path.relative_to(self.workspace).as_posix()
        receipt = self._edit_receipt(relative, before, after)
        return json.dumps({"ok": True, "path": relative, "bytes": receipt["bytes_after"], **receipt}, ensure_ascii=False)

    async def replace_text(self, args: dict[str, Any]) -> str:
        if self.policy is not None:
            self.policy.require_write(args["path"])
        path = safe_path(self.workspace, args["path"])
        text = path.read_text(encoding="utf-8")
        count = text.count(args["old"])
        if count != 1:
            raise ValueError(f"old 文本应恰好出现一次，实际 {count} 次")
        after = text.replace(args["old"], args["new"])
        path.write_text(after, encoding="utf-8")
        relative = path.relative_to(self.workspace).as_posix()
        return json.dumps({"ok": True, "path": args["path"], **self._edit_receipt(relative, text, after)}, ensure_ascii=False)

    async def apply_patch_batch(self, args: dict[str, Any]) -> str:
        pending: dict[Path, str] = {}
        originals: dict[Path, str] = {}
        for edit in args["edits"]:
            path_text = str(edit["path"])
            if self.policy is not None:
                self.policy.require_write(path_text)
            path = safe_path(self.workspace, path_text)
            current = pending.get(path)
            if current is None:
                current = path.read_text(encoding="utf-8")
                originals[path] = current
            old = str(edit["old"])
            count = current.count(old)
            if count != 1:
                raise ValueError(f"{path_text}: old text must occur exactly once, found {count}")
            pending[path] = current.replace(old, str(edit["new"]), 1)
        for path, content in pending.items():
            path.write_text(content, encoding="utf-8")
        return json.dumps(
            {
                "ok": True,
                "files": [
                    {
                        "path": path.relative_to(self.workspace).as_posix(),
                        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                        **self._edit_receipt(
                            path.relative_to(self.workspace).as_posix(),
                            originals.get(path, ""), content,
                        ),
                    }
                    for path, content in sorted(pending.items(), key=lambda item: str(item[0]))
                ],
                "note": "已批量写入并给出各文件差异；无需重读整文件确认。",
            },
            ensure_ascii=False,
        )

    async def render_html_pdf(self, args: dict[str, Any]) -> str:
        if self.policy is not None:
            self.policy.require_read(str(args["html"]))
            self.policy.require_write(str(args["out"]))
        result = await figure_render.render_html(
            self.workspace, str(args["html"]), str(args["out"]),
            workflow_id=self.workflow_id,
            width=int(args.get("width") or 1280),
            wait_ms=int(args.get("wait_ms") or 1200),
        )
        return json.dumps(result, ensure_ascii=False)

    async def render_drawio_pdf(self, args: dict[str, Any]) -> str:
        if self.policy is not None:
            self.policy.require_read(str(args["drawio"]))
            self.policy.require_write(str(args["out"]))
        result = await figure_render.render_drawio(
            self.workspace, str(args["drawio"]), str(args["out"]),
            workflow_id=self.workflow_id,
        )
        return json.dumps(result, ensure_ascii=False)

    async def artifact_summary(self, args: dict[str, Any]) -> str:
        records: list[dict[str, Any]] = []
        for raw_path in args["paths"]:
            path_text, path = existing_workspace_path(self.workspace, str(raw_path))
            if self.policy is not None:
                self.policy.require_read(path_text)
            if not path.is_file():
                # "Does this artifact exist yet?" is the primary question this
                # tool answers, so a missing file is a RESULT, not a failure.
                # Skills instruct the agent to probe here before deciding to
                # create or resume a candidate (and to check its own completion
                # marker), so raising would make an ordinary first-run probe
                # burn a recovery turn and read as if something were broken.
                records.append({
                    "path": path_text.replace("\\", "/").lstrip("/"),
                    "exists": False,
                    "bytes": 0,
                })
                continue
            raw = path.read_bytes()
            records.append(
                {
                    "path": path.relative_to(self.workspace).as_posix(),
                    "exists": True,
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "line_count": raw.count(b"\n")
                    + (1 if raw and not raw.endswith(b"\n") else 0)
                    if path.suffix.lower() in {".md", ".tex", ".txt", ".py", ".json", ".bib"}
                    else None,
                }
            )
        return json.dumps(records, ensure_ascii=False)

    async def search_files(self, args: dict[str, Any]) -> str:
        pattern = str(args["pattern"])
        mode = str(args.get("mode") or "auto").casefold()
        if mode not in {"regex", "literal", "auto"}:
            raise ValueError("search_files mode must be regex, literal, or auto")

        regex: re.Pattern[str] | None = None
        if mode in {"regex", "auto"}:
            try:
                regex = re.compile(pattern, re.I)
            except re.error:
                if mode == "regex":
                    raise

        # `auto` preserves ordinary regex matching. When a query contains a
        # backslash it also tries a literal match: Python regards commands such
        # as `\theta` as valid regex syntax, so compile-error fallback alone
        # cannot reliably search LaTeX source.
        literal = (
            pattern.casefold()
            if mode == "literal" or (mode == "auto" and "\\" in pattern)
            else None
        )

        def matches_line(line: str) -> bool:
            return bool(
                (regex is not None and regex.search(line))
                or (literal is not None and literal in line.casefold())
            )

        matches = []
        for path in workspace_glob(self.workspace, args.get("glob") or "**/*"):
            if not path.is_file() or path.stat().st_size > 5_000_000:
                continue
            relative = path.relative_to(self.workspace).as_posix()
            if self.policy is not None and not self.policy.can_read(relative):
                continue
            try:
                for line_no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if matches_line(line):
                        matches.append({"path": path.relative_to(self.workspace).as_posix(), "line": line_no, "text": line[:500]})
                    if len(matches) >= 200:
                        return json.dumps(matches, ensure_ascii=False)
            except OSError:
                pass
        return json.dumps(matches, ensure_ascii=False)

    async def run_python(self, args: dict[str, Any]) -> str:
        relative, script = existing_workspace_path(self.workspace, str(args["path"]))
        if self.policy is not None:
            self.policy.require_execute(relative)
        if script.suffix.lower() != ".py":
            raise ValueError("仅允许执行工作区内 .py 文件")
        if self.policy is not None and self.policy.skill_name == "comp-code":
            clean = await run_clean_python(
                self.workspace,
                args["path"],
                self.policy,
                args=(str(value) for value in args.get("args") or []),
                timeout=int(args.get("timeout") or 300),
            )
            return json.dumps(
                {
                    "exit_code": clean.returncode,
                    "stdout": clean.stdout,
                    "stderr": clean.stderr,
                    "clean_workspace": True,
                    "changed_paths": list(clean.changed_paths),
                },
                ensure_ascii=False,
            )
        python = _runtime_binary("python", "python.exe")
        command = [str(python), str(script), *[str(x) for x in args.get("args") or []]]
        bounded = await run_bounded_process(
            command,
            cwd=self.workspace,
            timeout=int(args.get("timeout") or 300),
            env={**os.environ, "PYTHONUTF8": "1", "MPLBACKEND": "Agg"},
        )
        if getattr(bounded, "cancelled", False):
            raise RuntimeError("Python execution was cancelled by workflow control")
        if bounded.timed_out:
            raise RuntimeError("Python execution timed out")
        if bounded.returncode != 0:
            detail = bounded.stderr.decode("utf-8", errors="replace")[-4000:].strip()
            raise RuntimeError(
                f"Python execution failed with exit code {bounded.returncode}: {detail or 'no stderr'}"
            )
        return json.dumps(
            {
                "exit_code": bounded.returncode,
                "stdout": bounded.stdout.decode("utf-8", errors="replace")[-20000:],
                "stderr": bounded.stderr.decode("utf-8", errors="replace")[-20000:],
            },
            ensure_ascii=False,
        )

    async def run_command(self, args: dict[str, Any]) -> str:
        shell_name = str(args.get("shell") or "powershell").lower()
        command_text = str(args.get("command") or "").strip()
        if not command_text:
            raise ValueError("command is required")
        if shell_name == "powershell":
            executable = shutil.which("pwsh.exe") or shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
            command = [str(executable), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command_text] if executable else []
        elif shell_name == "cmd":
            executable = os.environ.get("COMSPEC") or shutil.which("cmd.exe")
            command = [str(executable), "/d", "/s", "/c", command_text] if executable else []
        elif shell_name == "bash":
            executable = shutil.which("bash.exe") or shutil.which("bash")
            command = [str(executable), "-lc", command_text] if executable else []
        else:
            raise ValueError("shell must be powershell, cmd, or bash")
        if not command:
            raise RuntimeError(f"{shell_name} is not installed or is not visible in PATH")
        bounded = await run_bounded_process(
            command,
            cwd=self.workspace,
            timeout=int(args.get("timeout") or 600),
            env={**os.environ, "PYTHONUTF8": "1", "MPLBACKEND": "Agg", "MAS_WORKSPACE": str(self.workspace)},
        )
        if getattr(bounded, "cancelled", False):
            raise RuntimeError("command execution was cancelled by workflow control")
        if bounded.timed_out:
            raise RuntimeError("command execution timed out")
        if bounded.returncode != 0:
            stderr = bounded.stderr.decode("utf-8", errors="replace")[-8000:].strip()
            raise RuntimeError(f"{shell_name} command failed with exit code {bounded.returncode}: {stderr or 'no stderr'}")
        return json.dumps(
            {
                "shell": shell_name,
                "exit_code": bounded.returncode,
                "stdout": bounded.stdout.decode("utf-8", errors="replace")[-20000:],
                "stderr": bounded.stderr.decode("utf-8", errors="replace")[-20000:],
            },
            ensure_ascii=False,
        )

    def _require_job_workflow(self) -> str:
        if not self.workflow_id:
            raise ValueError("后台作业需要工作流上下文，编辑器直连模式不支持")
        return self.workflow_id

    async def start_python_job(self, args: dict[str, Any]) -> str:
        relative, _script = existing_workspace_path(self.workspace, str(args["path"]))
        if self.policy is not None:
            self.policy.require_execute(relative)
        workflow_id = self._require_job_workflow()
        if self.policy is None:
            raise ValueError("后台作业需要阶段权限策略")
        result = await asyncio.to_thread(
            python_jobs.start_python_job,
            self.workspace, str(args["path"]), self.policy, workflow_id,
            args=[str(value) for value in args.get("args") or []],
            timeout=int(args.get("timeout") or python_jobs.DEFAULT_JOB_TIMEOUT_SECONDS),
        )
        return json.dumps(result, ensure_ascii=False)

    async def poll_python_job(self, args: dict[str, Any]) -> str:
        workflow_id = self._require_job_workflow()
        result = await asyncio.to_thread(
            python_jobs.poll_python_job,
            workflow_id, str(args["job_id"]), wait_seconds=int(args.get("wait_seconds") or 0),
        )
        return json.dumps(result, ensure_ascii=False)

    async def read_job_log(self, args: dict[str, Any]) -> str:
        workflow_id = self._require_job_workflow()
        result = await asyncio.to_thread(
            python_jobs.read_job_log,
            workflow_id, str(args["job_id"]),
            stream=str(args.get("stream") or "stdout"),
            offset=int(args.get("offset") or 0),
            max_bytes=int(args.get("max_bytes") or 40000),
        )
        return json.dumps(result, ensure_ascii=False)

    async def stop_python_job(self, args: dict[str, Any]) -> str:
        workflow_id = self._require_job_workflow()
        result = await asyncio.to_thread(
            python_jobs.stop_python_job, workflow_id, str(args["job_id"]),
        )
        return json.dumps(result, ensure_ascii=False)

    async def scratch_python(self, args: dict[str, Any]) -> str:
        code = str(args.get("code") or "")
        if not code.strip():
            raise ValueError("临时代码不能为空")
        if len(code) > 100_000:
            raise ValueError("临时代码超过 100000 字符限制")
        _validate_scratch_code(code)
        python = _runtime_binary("python", "python.exe")
        with tempfile.TemporaryDirectory(prefix="amodeling-scratch-") as temporary:
            root = Path(temporary)
            script = root / "scratch.py"
            script.write_text(code, encoding="utf-8")
            bounded = await run_bounded_process(
                [str(python), str(script), *[str(x) for x in args.get("args") or []]],
                cwd=root,
                timeout=int(args.get("timeout") or 120),
                env=_scratch_environment(root, python),
            )
            if getattr(bounded, "cancelled", False):
                raise RuntimeError("Isolated Python experiment was cancelled by workflow control")
            if bounded.timed_out:
                raise RuntimeError("Isolated Python experiment timed out")
            return json.dumps(
                {
                    "exit_code": bounded.returncode,
                    "stdout": bounded.stdout.decode("utf-8", errors="replace")[-12000:],
                    "stderr": bounded.stderr.decode("utf-8", errors="replace")[-12000:],
                    "ephemeral": True,
                },
                ensure_ascii=False,
            )

    async def solve_optimization(self, args: dict[str, Any]) -> str:
        return await asyncio.to_thread(self._solve_optimization_sync, args)

    @staticmethod
    def _solve_optimization_sync(args: dict[str, Any]) -> str:
        import pulp

        objective = [float(c) for c in (args.get("objective") or [])]
        n = len(objective)
        if n == 0:
            raise ValueError("objective must have at least one coefficient")
        var_specs = list(args.get("variables") or [])
        sense = str(args.get("sense") or "minimize").lower()
        prob = pulp.LpProblem("mas_opt", pulp.LpMinimize if sense == "minimize" else pulp.LpMaximize)
        cat_map = {"continuous": "Continuous", "integer": "Integer", "binary": "Binary"}
        variables = []
        for i in range(n):
            spec = var_specs[i] if i < len(var_specs) else {}
            name = str(spec.get("name") or f"x{i}")
            vtype = cat_map.get(str(spec.get("type") or "continuous").lower(), "Continuous")
            low = spec.get("low", 0)
            high = spec.get("high", None)
            if vtype == "Binary":
                variables.append(pulp.LpVariable(name, cat="Binary"))
            else:
                variables.append(pulp.LpVariable(name, lowBound=low, upBound=high, cat=vtype))
        prob += pulp.lpSum(objective[i] * variables[i] for i in range(n)), "objective"
        integral = any(str((var_specs[i] if i < len(var_specs) else {}).get("type") or "continuous").lower() != "continuous" for i in range(n))
        for j, con in enumerate(args.get("constraints") or []):
            coeffs = [float(c) for c in (con.get("coeffs") or [])]
            if len(coeffs) != n:
                raise ValueError(f"constraint {j} has {len(coeffs)} coeffs, expected {n}")
            expr = pulp.lpSum(coeffs[i] * variables[i] for i in range(n))
            op = str(con.get("op"))
            rhs = float(con.get("rhs"))
            cname = str(con.get("name") or f"c{j}")
            prob += (expr <= rhs if op == "<=" else expr >= rhs if op == ">=" else expr == rhs), cname
        solver = pulp.PULP_CBC_CMD(msg=False, timeLimit=int(args.get("time_limit") or 60))
        prob.solve(solver)
        status = pulp.LpStatus[prob.status]
        out: dict[str, Any] = {
            "status": status,
            "optimal": status == "Optimal",
            "objective_value": pulp.value(prob.objective),
            "solution": {v.name: v.value() for v in variables},
        }
        if status == "Optimal" and not integral:
            # Duals + constraint slacks are only meaningful for the LP (no integers).
            out["duals"] = {name: c.pi for name, c in prob.constraints.items() if c.pi is not None}
            out["slacks"] = {name: c.slack for name, c in prob.constraints.items() if c.slack is not None}
        return json.dumps(out, ensure_ascii=False, default=float)

    async def solve_symbolic(self, args: dict[str, Any]) -> str:
        return await asyncio.to_thread(self._solve_symbolic_sync, args)

    @staticmethod
    def _solve_symbolic_sync(args: dict[str, Any]) -> str:
        import sympy

        op = str(args.get("operation"))
        expr_text = str(args.get("expression"))
        sym_name = str(args.get("symbol") or "x")
        symbol = sympy.Symbol(sym_name)
        local = {sym_name: symbol}
        transformations = sympy.parsing.sympy_parser.standard_transformations
        parse = lambda s: sympy.sympify(s, locals=local)  # noqa: E731
        order = int(args.get("order") or 1)
        try:
            if op == "solve":
                target = parse(expr_text.replace("=", "-(") + ")") if "=" in expr_text and "==" not in expr_text and "Eq(" not in expr_text else parse(expr_text)
                result = sympy.solve(target, symbol)
            elif op == "diff":
                result = sympy.diff(parse(expr_text), symbol, order)
            elif op == "integrate":
                result = sympy.integrate(parse(expr_text), symbol)
            elif op == "simplify":
                result = sympy.simplify(parse(expr_text))
            elif op == "expand":
                result = sympy.expand(parse(expr_text))
            elif op == "factor":
                result = sympy.factor(parse(expr_text))
            elif op == "series":
                point = args.get("point", 0)
                result = parse(expr_text).series(symbol, sympy.sympify(point), order + 1)
            elif op == "limit":
                point = args.get("point", 0)
                result = sympy.limit(parse(expr_text), symbol, sympy.sympify(point))
            else:
                raise ValueError(f"unsupported operation: {op}")
        except Exception as exc:  # SymPy raises many specific types; surface as tool evidence
            raise ValueError(f"symbolic {op} failed: {exc}") from exc
        return json.dumps(
            {"operation": op, "result": str(result), "latex": sympy.latex(result)},
            ensure_ascii=False,
        )

    async def check_latex(self, args: dict[str, Any]) -> str:
        main_rel = str(args.get("main") or "paper/main.tex")
        relative, main_path = existing_workspace_path(self.workspace, main_rel)
        if self.policy is not None:
            self.policy.require_read(relative)
        if not main_path.is_file():
            raise ValueError(f"{main_rel} not found")
        engine = _runtime_binary(str(Path("texlive") / "texmfs" / "install" / "miktex" / "bin" / "x64"), "xelatex.exe")
        command = [str(engine), "-interaction=nonstopmode", "-halt-on-error", "-file-line-error", main_path.name]
        if "miktex" in str(engine).casefold():
            command.insert(1, "--disable-installer")
        child_env = {**os.environ, "PYTHONUTF8": "1"}
        bounded = await run_bounded_process(
            command, cwd=main_path.parent, timeout=int(args.get("timeout") or 120), env=child_env, merge_stderr=True,
        )
        log = bounded.stdout.decode("utf-8", errors="replace")
        errors = re.findall(r"^(?:.*?:\d+:|!)\s*(.+)$", log, re.M)[:20]
        overfull = re.findall(r"Overfull \\hbox \(([0-9.]+)pt too wide\)", log)
        undefined = re.findall(r"(?:Reference|Citation)\s+[`']([^`']+)'\s+.*?undefined", log)
        pdf_ok = (main_path.parent / (main_path.stem + ".pdf")).is_file() and bounded.returncode == 0
        return json.dumps(
            {
                "compiled": pdf_ok,
                "returncode": bounded.returncode,
                "errors": errors,
                "overfull_hbox_pt": [float(x) for x in overfull][:20],
                "undefined_refs": sorted(set(undefined))[:20],
                "note": "轻量探针，不替代正式编译门禁；用于写作阶段自查。",
            },
            ensure_ascii=False,
        )

    async def profile_dataset(self, args: dict[str, Any]) -> str:
        relative, path = existing_workspace_path(self.workspace, str(args["path"]))
        if self.policy is not None:
            self.policy.require_read(relative)
        return await asyncio.to_thread(self._profile_dataset_sync, path)

    async def query_dataset(self, args: dict[str, Any]) -> str:
        relative, path = existing_workspace_path(self.workspace, str(args["path"]))
        if self.policy is not None:
            self.policy.require_read(relative)
        sql = str(args["sql"]).strip().rstrip(";")
        limit = min(1000, int(args.get("limit") or 200))
        return await asyncio.to_thread(self._query_dataset_sync, path, sql, limit)

    @staticmethod
    def _open_dataset(connection: Any, path: Path, table_name: str = "dataset") -> None:
        if table_name not in {"dataset", "__mas_source_dataset"}:
            raise ValueError("Invalid internal dataset table name")
        suffix = path.suffix.lower()
        escaped = str(path).replace("'", "''")
        if suffix == ".csv":
            connection.execute(f"CREATE VIEW {table_name} AS SELECT * FROM read_csv_auto('{escaped}', sample_size=-1)")
        elif suffix in {".parquet", ".pq"}:
            connection.execute(f"CREATE VIEW {table_name} AS SELECT * FROM read_parquet('{escaped}')")
        elif suffix in {".json", ".jsonl"}:
            connection.execute(f"CREATE VIEW {table_name} AS SELECT * FROM read_json_auto('{escaped}')")
        elif suffix in {".xlsx", ".xls"}:
            import pandas as pd

            # sheet_name=None reads EVERY sheet. A bare pd.read_excel(path) returns
            # only the first one, silently and without warning — a workbook holding
            # train/test/labels on separate sheets profiled as its first sheet alone,
            # so the Agent saw 100 of 600 rows and modelled a sixth of the data
            # believing it had all of it. The `__sheet` column keeps the origin of
            # every row visible so a query can still target one sheet.
            sheets = pd.read_excel(path, sheet_name=None)
            frames = []
            for name, sheet in sheets.items():
                if sheet.empty:
                    continue
                labelled = sheet.copy()
                labelled.insert(0, "__sheet", str(name))
                frames.append(labelled)
            if frames:
                frame = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
            else:
                frame = next(iter(sheets.values())) if sheets else pd.DataFrame()
            connection.register(table_name, frame)
        else:
            raise ValueError("Dataset must be CSV, Parquet, JSON, XLSX, or XLS")

    @classmethod
    def _profile_dataset_sync(cls, path: Path) -> str:
        if not path.is_file():
            raise FileNotFoundError(path.name)
        import duckdb

        connection = duckdb.connect(":memory:")
        try:
            cls._open_dataset(connection, path)
            rows = int(connection.execute("SELECT COUNT(*) FROM dataset").fetchone()[0])
            columns = connection.execute("DESCRIBE dataset").fetchall()
            sample = json.loads(connection.execute("SELECT * FROM dataset LIMIT 5").fetchdf().to_json(orient="records", date_format="iso"))
            profile = {
                "path": path.name,
                "bytes": path.stat().st_size,
                "rows": rows,
                "columns": [{"name": item[0], "type": item[1]} for item in columns],
                "wide": len(columns) > 50,
                "long": rows > 10_000,
                "sample": sample,
            }
            sheets = cls._excel_sheet_census(path)
            if sheets is not None:
                # Report the breakdown, not just the total: a workbook whose labels
                # live on a third sheet has to be visibly multi-sheet, otherwise the
                # Agent reads one number and assumes a flat table.
                profile["sheets"] = sheets
                profile["n_sheets"] = len(sheets)
            return json.dumps(profile, ensure_ascii=False)
        finally:
            connection.close()

    @staticmethod
    def _excel_sheet_census(path: Path) -> list[dict[str, Any]] | None:
        """Per-sheet row/column counts, or None for non-Excel inputs."""
        if path.suffix.lower() not in {".xlsx", ".xls"}:
            return None
        import pandas as pd

        census: list[dict[str, Any]] = []
        for name, sheet in pd.read_excel(path, sheet_name=None).items():
            census.append(
                {"sheet": str(name), "rows": int(len(sheet)), "columns": [str(c) for c in sheet.columns]}
            )
        return census

    @classmethod
    def _query_dataset_sync(cls, path: Path, sql: str, limit: int) -> str:
        import duckdb

        connection = duckdb.connect(":memory:")
        try:
            cls._open_dataset(connection, path, "__mas_source_dataset")
            connection.execute("CREATE TEMP TABLE dataset AS SELECT * FROM __mas_source_dataset")
            try:
                connection.unregister("__mas_source_dataset")
            except Exception:
                connection.execute("DROP VIEW IF EXISTS __mas_source_dataset")
            connection.execute("SET enable_external_access=false")
            _validate_dataset_query(connection, sql)
            frame = connection.execute(f"SELECT * FROM ({sql}) AS result LIMIT {limit}").fetchdf()
            return frame.to_json(orient="records", force_ascii=False, date_format="iso")
        finally:
            connection.close()

    async def web_search(self, args: dict[str, Any]) -> str:
        query = args["query"]
        maximum = int(args.get("max_results") or 6)
        headers = {"User-Agent": "Mozilla/5.0 AModeling/1.0"}
        url = "https://html.duckduckgo.com/html/?q=" + quote_plus(query)
        response = await self._network.get(
            url,
            headers=headers,
            max_bytes=2 * 1024 * 1024,
            allowed_content_types=("text/",),
            cache_ttl_seconds=1800,
        )
        soup = BeautifulSoup(response.text, "html.parser")
        results = []
        for item in soup.select(".result"):
            anchor = item.select_one(".result__a")
            if not anchor:
                continue
            snippet = item.select_one(".result__snippet")
            results.append({"title": anchor.get_text(" ", strip=True), "url": anchor.get("href"), "snippet": snippet.get_text(" ", strip=True) if snippet else ""})
            if len(results) >= maximum:
                break
        return json.dumps(results, ensure_ascii=False)

    async def web_fetch(self, args: dict[str, Any]) -> str:
        url = args["url"]
        headers = {"User-Agent": "Mozilla/5.0 AModeling/1.0"}
        response = await self._network.get(
            url,
            headers=headers,
            max_bytes=5 * 1024 * 1024,
            allowed_content_types=("text/", "application/xml"),
            cache_ttl_seconds=3600,
        )
        if "text" not in response.headers.get("content-type", "") and "html" not in response.headers.get("content-type", ""):
            raise ValueError("目标不是可读网页文本")
        soup = BeautifulSoup(response.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "aside"]):
            tag.decompose()
        text = re.sub(r"\n{3,}", "\n\n", unescape(soup.get_text("\n", strip=True)))
        return text[: int(args.get("max_chars") or 15000)]

    async def scholar_search(self, args: dict[str, Any]) -> str:
        query = args["query"]
        maximum = int(args.get("max_results") or 6)
        encoded = quote_plus(query)
        sources = [
            ("semantic_scholar", f"https://api.semanticscholar.org/graph/v1/paper/search?query={encoded}&limit={maximum}&fields=title,authors,year,venue,abstract,citationCount,externalIds,url"),
            ("crossref", f"https://api.crossref.org/works?query={encoded}&rows={maximum}"),
            ("openalex", f"https://api.openalex.org/works?search={encoded}&per-page={maximum}"),
        ]
        headers = {"User-Agent": "AModeling/1.0 (academic workflow)"}
        for source, url in sources:
            try:
                response = await self._network.get(
                    url,
                    headers=headers,
                    max_bytes=5 * 1024 * 1024,
                    allowed_content_types=("application/json",),
                    cache_ttl_seconds=86400,
                )
                data = response.json()
                normalized = _normalize_scholar(source, data, maximum)
                if normalized:
                    return json.dumps(normalized, ensure_ascii=False)
            except Exception:
                continue
        return "[]"


def _runtime_binary(directory: str, filename: str) -> Path:
    candidates: list[Path] = []
    if filename == "python.exe":
        configured = os.environ.get("MAS_PYTHON")
        if configured:
            candidates.insert(0, Path(configured))
        # The backend itself may be launched from a virtual environment that is
        # not exposed through PATH. Reusing its interpreter is the most reliable
        # user-installed Python fallback for workspace tools.
        candidates.append(Path(sys.executable))
        command = shutil.which("python")
        if command:
            candidates.append(Path(command))
    else:
        command = shutil.which(filename) or shutil.which(Path(filename).stem)
        if command:
            candidates.append(Path(command))
    for path in candidates:
        if path.exists():
            return path
    raise RuntimeError(f"运行时组件缺失：{directory}/{filename}")


def _normalize_scholar(source: str, data: dict[str, Any], maximum: int) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if source == "semantic_scholar":
        for item in data.get("data", [])[:maximum]:
            results.append({"title": item.get("title"), "authors": [x.get("name") for x in item.get("authors", [])], "year": item.get("year"), "venue": item.get("venue"), "doi": (item.get("externalIds") or {}).get("DOI"), "url": item.get("url"), "abstract": item.get("abstract"), "source": source})
    elif source == "crossref":
        for item in data.get("message", {}).get("items", [])[:maximum]:
            authors = [" ".join(filter(None, (x.get("given"), x.get("family")))) for x in item.get("author", [])]
            year_parts = (item.get("published-print") or item.get("published-online") or {}).get("date-parts", [[None]])
            results.append({"title": (item.get("title") or [""])[0], "authors": authors, "year": year_parts[0][0], "venue": (item.get("container-title") or [""])[0], "doi": item.get("DOI"), "url": item.get("URL"), "source": source})
    else:
        for item in data.get("results", [])[:maximum]:
            results.append({"title": item.get("display_name"), "authors": [x.get("author", {}).get("display_name") for x in item.get("authorships", [])], "year": item.get("publication_year"), "venue": (item.get("primary_location") or {}).get("source", {}).get("display_name") if (item.get("primary_location") or {}).get("source") else None, "doi": item.get("doi"), "url": item.get("id"), "source": source})
    return results
