from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .config import APP_NAME, settings
from .database import db
from .routers import artifacts, connections, editor, quality, settings as settings_router, workflows, ws
from .services.workflow_engine import engine
from .services.latex_packages import recover_interrupted_package_installs
from .services.parent_watchdog import configured_parent_pid, watch_parent_process


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings.ensure()
    db.initialize()
    recover_interrupted_package_installs()
    await engine.startup(recover=True)
    parent_pid = configured_parent_pid()
    parent_watchdog = asyncio.create_task(watch_parent_process(parent_pid)) if parent_pid else None
    try:
        yield
    finally:
        if parent_watchdog:
            parent_watchdog.cancel()
            with suppress(asyncio.CancelledError):
                await parent_watchdog
        await engine.shutdown()


app = FastAPI(title=APP_NAME, version=__version__, lifespan=lifespan)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(workflows.router)
app.include_router(artifacts.router)
app.include_router(editor.router)
app.include_router(connections.router)
app.include_router(settings_router.router)
app.include_router(quality.router)
app.include_router(ws.router)


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "name": APP_NAME, "version": __version__}


web_dist = Path(__file__).resolve().parents[2] / "web" / "dist"
if web_dist.exists():
    assets = web_dist / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{full_path:path}")
    def spa(full_path: str):
        target = web_dist / full_path
        if full_path and target.is_file():
            return FileResponse(target)
        return FileResponse(web_dist / "index.html")
