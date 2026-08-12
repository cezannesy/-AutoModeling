from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import pytest_asyncio

from amodeling.config import settings
from amodeling.database import db, now
from amodeling.services.workflow_engine import engine


@pytest.fixture
def seeded_user_connection() -> str:
    """Seed a dummy user API connection so engine.start() can build an execution
    revision in the default "user" API mode.

    Starting a workflow now creates an immutable execution revision, which in user
    mode requires at least one ``connection_profiles`` row for the provider. Tests
    that drive the engine with a fake runner never make a real API call, but the
    revision is still built at start, so they need this row to exist. Opt-in (not
    autouse) so connection-counting/no-connection tests are unaffected.
    """
    connection_id = "conn_test_openai"
    timestamp = now()
    db.execute(
        "INSERT OR REPLACE INTO connection_profiles"
        "(id,name,base_url,api_key_encrypted,default_model,kind,provider_group,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            connection_id, "test-openai", "https://example.invalid/v1", "",
            "gpt-5.6-sol", "user", "openai", timestamp, timestamp,
        ),
    )
    return connection_id


@pytest_asyncio.fixture(autouse=True)
async def isolated_data(tmp_path: Path):
    old_data = settings.data_dir
    old_path = db.path
    object.__setattr__(settings, "data_dir", tmp_path)
    db.path = tmp_path / "db" / "test.db"
    settings.ensure()
    db.initialize()
    engine.tasks.clear()
    engine.controls.clear()
    engine.runner = None
    yield tmp_path
    for task in engine.tasks.values():
        if not task.done():
            task.cancel()
    if engine.tasks:
        await asyncio.gather(*engine.tasks.values(), return_exceptions=True)
    engine.tasks.clear()
    engine.controls.clear()
    engine.runner = None
    object.__setattr__(settings, "data_dir", old_data)
    db.path = old_path
