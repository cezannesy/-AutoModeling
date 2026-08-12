from __future__ import annotations

from pathlib import Path

from amodeling.config import _layout_asset


def test_layout_asset_resolves_source_tree(tmp_path: Path) -> None:
    module = tmp_path / "repo" / "apps" / "api" / "amodeling" / "config.py"
    runtime = tmp_path / "repo" / "runtime"
    module.parent.mkdir(parents=True)
    module.touch()
    runtime.mkdir()

    assert _layout_asset(module, "runtime") == runtime


def test_layout_asset_resolves_packaged_resources(tmp_path: Path) -> None:
    module = tmp_path / "portable" / "resources" / "api" / "amodeling" / "config.py"
    runtime = tmp_path / "portable" / "resources" / "runtime"
    module.parent.mkdir(parents=True)
    module.touch()
    runtime.mkdir()

    assert _layout_asset(module, "runtime") == runtime
