from __future__ import annotations

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..services.events import hub


router = APIRouter(tags=["websocket"])


@router.websocket("/ws/{workflow_id}")
async def workflow_socket(websocket: WebSocket, workflow_id: str) -> None:
    try:
        after_id = max(0, int(websocket.query_params.get("cursor", "0")))
    except ValueError:
        after_id = 0
    await hub.connect(workflow_id, websocket)
    try:
        last_id = await hub.replay(workflow_id, websocket, after_id)
        await websocket.send_json(
            {
                "type": "connected",
                "entity": "connection",
                "workflow_id": workflow_id,
                "event_id": last_id,
            }
        )
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await hub.disconnect(workflow_id, websocket)
