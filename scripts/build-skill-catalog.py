from __future__ import annotations

import shutil
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

from amodeling.services.skill_catalog import compile_catalog  # noqa: E402


def main() -> None:
    cache = ROOT / "build-cache" / "skill-catalog"
    staging = ROOT / "build-cache" / ".skill-catalog-staging"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    catalog = compile_catalog(staging)
    catalog_id = str(catalog["catalog_id"])

    skill_root = ROOT / "apps" / "api" / "amodeling" / "skills"
    shutil.copy2(skill_root / "LICENSE", staging / "LICENSE")
    shutil.copy2(skill_root / "provenance.json", staging / "provenance.json")
    shutil.rmtree(cache, ignore_errors=True)
    staging.replace(cache)

    print(catalog_id)


if __name__ == "__main__":
    main()
