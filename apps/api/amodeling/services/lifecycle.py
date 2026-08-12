from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from ..database import db, now
from .events import hub


LifecycleKind = Literal["model", "tool", "gate", "commit"]


class WorkflowPausePendingError(RuntimeError):
    """Raised by the lifecycle interceptor when a user pause is pending.

    This is a *cooperative pause signal*, NOT a gate/quality failure. It exists
    as a distinct type so the step driver can catch it BEFORE the generic
    ``except Exception`` gate-repair path and park the workflow cleanly (paused +
    resumable) in one pass. Previously the interceptor raised a plain
    ``RuntimeError``; the driver mistook it for a failed gate, logged "Attempt N
    failed a policy or quality gate; retrying", and thrashed the model turn (each
    retry re-hit the pending flag) until the step failed outright — turning a
    benign user pause into an unrecoverable failed workflow. Subclasses
    ``RuntimeError`` so any legacy broad handler still degrades gracefully.
    """

    def __init__(self, kind: str, workflow_id: str) -> None:
        super().__init__(f"Workflow pause is pending before {kind}")
        self.kind = kind
        self.workflow_id = workflow_id


def _consume_observer_result(task: asyncio.Task[None]) -> None:
    try:
        task.exception()
    except BaseException:
        pass


@dataclass(frozen=True)
class LifecycleTicket:
    id: str
    kind: LifecycleKind
    workflow_id: str
    step_run_id: str | None
    name: str
    started: float
    started_at: str


class LifecycleInterceptors:
    """Fixed core interceptors, deliberately not a general-purpose hook system."""

    @staticmethod
    def _before(
        kind: LifecycleKind,
        workflow_id: str,
        name: str,
        *,
        step_run_id: str | None = None,
    ) -> LifecycleTicket:
        workflow = db.one(
            "SELECT status,pause_pending FROM workflows WHERE id=?", (workflow_id,)
        )
        if not workflow:
            raise RuntimeError("Lifecycle interceptor could not find the workflow")
        if workflow["status"] != "running":
            raise RuntimeError(f"Workflow cannot begin {kind} while {workflow['status']}")
        if workflow.get("pause_pending"):
            raise WorkflowPausePendingError(kind, workflow_id)
        if kind == "commit" and step_run_id:
            step_run = db.one("SELECT status FROM step_runs WHERE id=?", (step_run_id,))
            if not step_run or step_run["status"] not in {"running", "paused", "interrupted"}:
                raise RuntimeError("Step run is not eligible for atomic commit")
        return LifecycleTicket(
            id=f"span_{uuid.uuid4().hex}",
            kind=kind,
            workflow_id=workflow_id,
            step_run_id=step_run_id,
            name=name,
            started=time.perf_counter(),
            started_at=now(),
        )

    @staticmethod
    def _after(
        ticket: LifecycleTicket,
        *,
        status: str,
        counters: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        completed = now()
        duration_ms = max(0.0, (time.perf_counter() - ticket.started) * 1000)
        db.execute(
            """INSERT INTO performance_spans(
                   id,workflow_id,step_run_id,category,duration_ms,counters,started_at,completed_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                ticket.id,
                ticket.workflow_id,
                ticket.step_run_id,
                ticket.kind,
                duration_ms,
                json.dumps({"name": ticket.name, "status": status, **(counters or {})}, separators=(",", ":")),
                ticket.started_at,
                completed,
            ),
        )
        db.append_event(
            ticket.workflow_id,
            f"after_{ticket.kind}",
            payload={
                "name": ticket.name,
                "status": status,
                "duration_ms": round(duration_ms, 3),
                "evidence": evidence or {},
            },
            step_run_id=ticket.step_run_id,
        )
        try:
            event_id = hub.enqueue(
                ticket.workflow_id,
                {
                    "type": f"after_{ticket.kind}",
                    "entity": "performance",
                    "name": ticket.name,
                    "status": status,
                    "duration_ms": round(duration_ms, 3),
                },
            )
            try:
                task = asyncio.get_running_loop().create_task(hub.dispatch(event_id))
                task.add_done_callback(_consume_observer_result)
            except RuntimeError:
                # The durable outbox row remains available for the next replay/dispatcher.
                pass
        except Exception:
            # Observation delivery is fail-open; core state and evidence are already durable.
            pass

    def before_model(self, workflow_id: str, **kwargs: Any) -> LifecycleTicket:
        return self._before("model", workflow_id, str(kwargs.pop("name", "model")), **kwargs)

    def after_model(self, ticket: LifecycleTicket, **kwargs: Any) -> None:
        self._after(ticket, **kwargs)

    def before_tool(self, workflow_id: str, **kwargs: Any) -> LifecycleTicket:
        return self._before("tool", workflow_id, str(kwargs.pop("name", "tool")), **kwargs)

    def after_tool(self, ticket: LifecycleTicket, **kwargs: Any) -> None:
        self._after(ticket, **kwargs)

    def before_gate(self, workflow_id: str, **kwargs: Any) -> LifecycleTicket:
        return self._before("gate", workflow_id, str(kwargs.pop("name", "gate")), **kwargs)

    def after_gate(self, ticket: LifecycleTicket, **kwargs: Any) -> None:
        self._after(ticket, **kwargs)

    def before_commit(self, workflow_id: str, **kwargs: Any) -> LifecycleTicket:
        return self._before("commit", workflow_id, str(kwargs.pop("name", "atomic_commit")), **kwargs)

    def after_commit(self, ticket: LifecycleTicket, **kwargs: Any) -> None:
        self._after(ticket, **kwargs)


lifecycle = LifecycleInterceptors()
