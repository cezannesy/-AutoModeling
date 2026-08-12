from __future__ import annotations

from fastapi import APIRouter

from ..config import settings
from ..database import db, now
from ..schemas import ResourceProfileUpdate, SettingsUpdate
from ..services.resources import resource_limits
from ..services.dependency_discovery import dependency_report


router = APIRouter(prefix="/api/settings", tags=["settings"])


@router.get("")
def get_settings() -> dict:
    return {"settings": {row["key"]: row["value"] for row in db.all("SELECT key,value FROM settings ORDER BY key")}}


@router.put("")
def put_settings(body: SettingsUpdate) -> dict:
    for key, value in body.settings.items():
        if "api_key" in key.lower() or "secret" in key.lower():
            continue
        db.execute(
            "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            (key, value, now()),
        )
    return {"ok": True}


@router.get("/data-dir")
def data_dir() -> dict:
    return {"data_dir": str(settings.data_dir)}


@router.get("/dependencies")
def get_dependencies() -> dict:
    return dependency_report()


@router.get("/resource-profile")
def get_resource_profile() -> dict:
    limits = resource_limits()
    configured = db.one("SELECT value FROM settings WHERE key='resource_profile'")
    return {
        "configured": configured["value"] if configured else "auto",
        "effective": limits.profile,
        "memory_gb": limits.memory_gb,
        "agent_concurrency": limits.agent_concurrency,
        "local_process_concurrency": limits.local_process_concurrency,
        "process_memory_mb": limits.process_memory_mb,
    }


@router.put("/resource-profile")
def put_resource_profile(body: ResourceProfileUpdate) -> dict:
    db.execute(
        """INSERT INTO settings(key,value,updated_at) VALUES('resource_profile',?,?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
        (body.profile, now()),
    )
    return get_resource_profile()
