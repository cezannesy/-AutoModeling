from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


APP_NAME = "AModeling"
APP_VERSION = "0.1.0"


def _layout_asset(module_file: Path, *parts: str) -> Path:
    """Resolve an asset in either the source tree or Electron resources tree."""
    resolved = module_file.resolve()
    source = resolved.parents[3].joinpath(*parts)
    packaged = resolved.parents[2].joinpath(*parts)
    if source.exists():
        return source
    if packaged.exists():
        return packaged
    return source


def _default_data_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(os.environ.get("MAS_DATA_DIR", Path(base) / "AModeling"))


@dataclass(frozen=True)
class Settings:
    data_dir: Path = _default_data_dir()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "db" / "studio.db"

    @property
    def workspaces_dir(self) -> Path:
        return self.data_dir / "workspaces"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def miktex_extensions_dir(self) -> Path:
        """Writable TeX extension root, separate from the system TeX installation."""
        return self.data_dir / "tex-extensions"

    @property
    def template_dir(self) -> Path:
        configured = os.environ.get("MAS_TEMPLATE_DIR")
        if configured:
            return Path(configured)
        source = _layout_asset(Path(__file__), "resources", "templates")
        if source.exists():
            return source
        return _layout_asset(Path(__file__), "templates")

    def ensure(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.workspaces_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.miktex_extensions_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
