from __future__ import annotations

import json
from pathlib import Path

import pytest

from amodeling.services.code_execution import (
    CodeIsolationError,
    audit_code_independence,
    run_clean_python,
)
from amodeling.services.policy import policy_for_step


def _workspace(root: Path, source: str) -> None:
    (root / "code").mkdir(parents=True)
    (root / "figures").mkdir()
    (root / "modeling").mkdir()
    (root / "user_data").mkdir()
    (root / "PROBLEM_ANALYSIS.md").write_text("problem", encoding="utf-8")
    (root / "MODELING_REPORT.md").write_text("model", encoding="utf-8")
    (root / "modeling" / "secret.py").write_text("SECRET = 42", encoding="utf-8")
    (root / "code" / "main.py").write_text(source, encoding="utf-8")


@pytest.mark.asyncio
async def test_clean_run_excludes_modeling_and_copies_only_generated_outputs(tmp_path: Path) -> None:
    _workspace(
        tmp_path,
        """from pathlib import Path
import json
Path('figures').mkdir(exist_ok=True)
Path('RESULTS.md').write_text('# Results\\n\\nvalue = 7\\n', encoding='utf-8')
Path('figures/all_results.json').write_text(json.dumps({'value': 7}), encoding='utf-8')
""",
    )
    policy = policy_for_step("comp-code")

    result = await run_clean_python(tmp_path, "code/main.py", policy)

    assert result.returncode == 0
    assert set(result.changed_paths) >= {"RESULTS.md", "figures/all_results.json"}
    assert json.loads((tmp_path / "figures" / "all_results.json").read_text()) == {"value": 7}
    assert (tmp_path / "modeling" / "secret.py").is_file()


@pytest.mark.parametrize(
    "source,marker",
    [
        ("import modeling.solve\n", "modeling"),
        ("import runpy\nrunpy.run_path('modeling/solve.py')\n", "runpy"),
        ("import os\nprint(os.environ.get('MAS_DATA_DIR'))\n", "os.environ"),
        ("import requests\nrequests.get('https://example.test')\n", "requests"),
        ("from pathlib import Path\nprint(Path.home())\n", "Path.home"),
    ],
)
def test_independence_audit_blocks_boundary_bypasses(
    tmp_path: Path, source: str, marker: str
) -> None:
    _workspace(tmp_path, source)

    issues = audit_code_independence(tmp_path)

    assert issues
    assert marker.lower() in " ".join(issues).lower()


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess\nsubprocess.run(['echo', 'hi'])\n",
        "import multiprocessing as mp\nprint(mp.cpu_count())\n",
        "import concurrent.futures as cf\nprint(cf.ProcessPoolExecutor)\n",
    ],
)
def test_independence_audit_allows_parallelism(tmp_path: Path, source: str) -> None:
    # subprocess / multiprocessing / concurrent.futures are permitted in the
    # coding stage so agents can run large parallel computations (product
    # decision). They must NOT be flagged by the independence audit.
    _workspace(tmp_path, source)
    assert audit_code_independence(tmp_path) == []


@pytest.mark.parametrize(
    "source,marker",
    [
        ("import socket\ns = socket.socket()\n", "socket"),
        ("import requests\nrequests.get('https://example.test')\n", "requests"),
        ("import urllib.request\nurllib.request.urlopen('https://example.test')\n", "urllib"),
    ],
)
def test_independence_audit_still_blocks_in_code_networking(
    tmp_path: Path, source: str, marker: str
) -> None:
    # Networking stays routed through the controlled MCP tools even though
    # subprocess is now allowed: raw in-code network libraries remain forbidden.
    _workspace(tmp_path, source)
    issues = audit_code_independence(tmp_path)
    assert issues
    assert marker.lower() in " ".join(issues).lower()


@pytest.mark.asyncio
async def test_clean_run_treats_nonzero_exit_as_failure(tmp_path: Path) -> None:
    _workspace(tmp_path, "raise SystemExit(9)\n")

    with pytest.raises(CodeIsolationError, match="exit code 9"):
        await run_clean_python(tmp_path, "code/main.py", policy_for_step("comp-code"))


@pytest.mark.asyncio
async def test_single_clean_execution_uses_authoritative_args(tmp_path: Path) -> None:
    _workspace(
        tmp_path,
        """import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--value', required=True, type=int)
args = parser.parse_args()
Path('figures').mkdir(exist_ok=True)
Path('RESULTS.md').write_text(f'# Results\\n\\nvalue = {args.value}\\n', encoding='utf-8')
Path('figures/all_results.json').write_text(json.dumps({'value': args.value}), encoding='utf-8')
""",
    )
    policy = policy_for_step("comp-code")
    authoritative_args = ("--value", "17")

    await run_clean_python(
        tmp_path,
        "code/main.py",
        policy,
        args=authoritative_args,
    )
    assert json.loads((tmp_path / "figures" / "all_results.json").read_text()) == {
        "value": 17
    }


@pytest.mark.asyncio
async def test_single_clean_execution_accepts_volatile_elapsed_metadata(tmp_path: Path) -> None:
    _workspace(
        tmp_path,
        """import json
import time
from pathlib import Path

elapsed = time.perf_counter_ns()
Path('figures').mkdir(exist_ok=True)
Path('RESULTS.md').write_text(f'# Results\\n\\nelapsed_seconds = {elapsed}\\n', encoding='utf-8')
Path('figures/all_results.json').write_text(json.dumps({'value': 7, 'elapsed_seconds': elapsed}), encoding='utf-8')
""",
    )

    result = await run_clean_python(
        tmp_path,
        "code/main.py",
        policy_for_step("comp-code"),
    )

    payload = json.loads((tmp_path / "figures" / "all_results.json").read_text())
    assert result.returncode == 0
    assert payload["value"] == 7
    assert isinstance(payload["elapsed_seconds"], int)


@pytest.mark.asyncio
async def test_clean_run_resolves_sibling_module_imports(tmp_path: Path) -> None:
    """A multi-module code/ layout must import flat, exactly as the skills document.

    The bundled interpreter is the Windows embeddable distribution, whose
    python311._pth makes CPython ignore PYTHONPATH and skip prepending the script
    directory. Without the launcher bootstrap, `from common import ...` and
    `import q1` raised ModuleNotFoundError, so every per-problem solve() was
    skipped and the step shipped an all_results.json full of empty objects.
    """
    _workspace(
        tmp_path,
        """import json
import q1
from common import SEED
from pathlib import Path
payload = {"seed": SEED, "q1": q1.solve()}
Path('figures').mkdir(exist_ok=True)
Path('figures/all_results.json').write_text(json.dumps(payload), encoding='utf-8')
""",
    )
    (tmp_path / "code" / "common.py").write_text("SEED = 7\n", encoding="utf-8")
    (tmp_path / "code" / "q1.py").write_text(
        "from common import SEED\n\n\ndef solve():\n    return {'objective': 42, 'seed': SEED}\n",
        encoding="utf-8",
    )
    policy = policy_for_step("comp-code")

    result = await run_clean_python(tmp_path, "code/main.py", policy)

    assert result.returncode == 0, result.stderr
    written = json.loads((tmp_path / "figures" / "all_results.json").read_text(encoding="utf-8"))
    assert written == {"seed": 7, "q1": {"objective": 42, "seed": 7}}


@pytest.mark.asyncio
async def test_clean_run_keeps_main_guard_and_root_cwd(tmp_path: Path) -> None:
    """Launching through runpy must preserve __main__ and the workspace-root cwd."""
    _workspace(
        tmp_path,
        """import json
from pathlib import Path
ran_guard = False
if __name__ == "__main__":
    ran_guard = True
# MODELING_REPORT.md is a root-relative read input; cwd must stay at the clean root.
seen_root_input = Path('MODELING_REPORT.md').is_file()
Path('figures').mkdir(exist_ok=True)
Path('figures/all_results.json').write_text(
    json.dumps({"guard": ran_guard, "root_cwd": seen_root_input, "name": __name__}),
    encoding='utf-8',
)
""",
    )
    policy = policy_for_step("comp-code")

    result = await run_clean_python(tmp_path, "code/main.py", policy)

    assert result.returncode == 0, result.stderr
    payload = json.loads((tmp_path / "figures" / "all_results.json").read_text(encoding="utf-8"))
    assert payload == {"guard": True, "root_cwd": True, "name": "__main__"}
