from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from typing import Any

from fastapi import WebSocket

from ..database import db, now


def _entity_for(event_type: str) -> str:
    if event_type.startswith(("agent_", "tool_")):
        return "agent"
    if event_type.startswith("citation_"):
        return "citation"
    if event_type.startswith("quality_"):
        return "quality"
    if event_type.startswith("artifact_"):
        return "artifact"
    if event_type.startswith("checkpoint_"):
        return "checkpoint"
    if event_type.startswith("step_"):
        return "step"
    return "workflow"


class EventHub:
    def __init__(self) -> None:
        self._clients: dict[str, set[WebSocket]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def connect(self, workflow_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._clients[workflow_id].add(websocket)

    async def replay(self, workflow_id: str, websocket: WebSocket, after_id: int) -> int:
        rows = db.all(
            "SELECT id,payload FROM event_outbox WHERE workflow_id=? AND id>? "
            "ORDER BY id LIMIT 1000",
            (workflow_id, max(0, after_id)),
        )
        last_id = after_id
        for row in rows:
            try:
                event = json.loads(row.get("payload") or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            await websocket.send_json(event)
            last_id = int(row["id"])
        if len(rows) == 1000:
            await websocket.send_json(
                {
                    "type": "reconcile_required",
                    "entity": "workflow",
                    "workflow_id": workflow_id,
                    "event_id": last_id,
                }
            )
        return last_id

    async def disconnect(self, workflow_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            self._clients[workflow_id].discard(websocket)

    def enqueue(self, workflow_id: str, event: dict[str, Any]) -> int:
        event_type = str(event.get("type") or "event")
        entity = str(event.get("entity") or _entity_for(event_type))
        operation = str(event.get("operation") or event_type)
        timestamp = now()
        event_id = db.execute(
            "INSERT INTO event_outbox("
            "workflow_id,entity,operation,entity_cursor,entity_version,payload,priority,status,created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                workflow_id,
                entity,
                operation,
                None,
                event.get("version"),
                "{}",
                50 if entity in {"workflow", "step", "checkpoint"} else 100,
                "pending",
                timestamp,
            ),
        )
        outbound = {
            **event,
            "event_id": event_id,
            "cursor": str(event_id),
            "entity": entity,
            "operation": operation,
            "workflow_id": workflow_id,
        }
        db.execute(
            "UPDATE event_outbox SET entity_cursor=?,payload=? WHERE id=?",
            (str(event_id), json.dumps(outbound, ensure_ascii=False), event_id),
        )
        return event_id

    async def dispatch(self, event_id: int) -> None:
        row = db.one(
            "SELECT workflow_id,payload FROM event_outbox WHERE id=?",
            (event_id,),
        )
        if not row:
            return
        try:
            outbound = json.loads(row.get("payload") or "{}")
        except json.JSONDecodeError:
            return
        if not isinstance(outbound, dict):
            return
        workflow_id = str(row["workflow_id"])
        dead: list[WebSocket] = []
        for socket in list(self._clients.get(workflow_id, ())):
            try:
                await socket.send_json(outbound)
            except Exception:
                dead.append(socket)
        db.execute(
            "UPDATE event_outbox SET status='published',published_at=? WHERE id=?",
            (now(), event_id),
        )
        if dead:
            async with self._lock:
                for socket in dead:
                    self._clients[workflow_id].discard(socket)

    async def publish(self, workflow_id: str, event: dict[str, Any]) -> None:
        await self.dispatch(self.enqueue(workflow_id, event))


hub = EventHub()
