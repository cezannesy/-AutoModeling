from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


python = Path(os.environ["PROBE_PY"])
api_dir = Path(os.environ["PROBE_API"])
workspace = Path(os.environ["PROBE_WS"])
bootstrap = (
    "import runpy,sys;"
    f"sys.path.insert(0,{str(api_dir)!r});"
    "runpy.run_module('amodeling.services.mcp_stdio',run_name='__main__')"
)
process = subprocess.Popen(
    [
        str(python), "-c", bootstrap, str(workspace), "comp-prob-analysis",
        json.dumps(["PROBLEM_ANALYSIS.md"]), "probe-workflow", "probe-step",
    ],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
)
assert process.stdin and process.stdout and process.stderr
for message in (
    {
        "jsonrpc": "2.0", "id": 0, "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "probe", "version": "1"},
        },
    },
    {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
    {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
):
    process.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode())
process.stdin.flush()

for index in range(2):
    line = process.stdout.readline()
    print(
        "response", index, "bytes", len(line), "ascii", all(byte < 128 for byte in line),
        "prefix", repr(line[:160]),
    )
    parsed = json.loads(line)
    print("keys", sorted(parsed), "tool_count", len(parsed.get("result", {}).get("tools", [])))

process.terminate()
try:
    _, stderr = process.communicate(timeout=5)
except subprocess.TimeoutExpired:
    process.kill()
    _, stderr = process.communicate()
print("stderr", repr(stderr[:2000]))
