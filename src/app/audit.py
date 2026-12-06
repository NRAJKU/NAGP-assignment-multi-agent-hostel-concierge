"""Structured audit logger for request lifecycle, approvals, budgets, and security events."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from src.app.context import TrustedContext

logger = logging.getLogger("concierge.audit")


class AuditEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: datetime
    event_type: str = Field(min_length=1)
    request_id: str | None = None
    correlation_id: str | None = None
    session_id: str | None = None
    guest_id: str | None = None
    room_number: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class AuditLogger:
    """Async-safe structured JSON audit emitter writing to log stream, optional JSONL, and memory."""

    def __init__(
        self,
        *,
        log_path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        max_memory_events: int = 500,
    ) -> None:
        self._log_path = log_path
        self._clock = clock or (lambda: datetime.now(UTC))
        self._max_memory_events = max_memory_events
        self._events: list[AuditEvent] = []
        self._lock = asyncio.Lock()

    async def emit(
        self,
        event_type: str,
        *,
        context: TrustedContext | None = None,
        details: dict[str, Any] | None = None,
    ) -> AuditEvent:
        event = AuditEvent(
            timestamp=self._clock(),
            event_type=event_type,
            request_id=context.request_id if context else None,
            correlation_id=context.correlation_id if context else None,
            session_id=context.session_id if context else None,
            guest_id=context.guest_id if context else None,
            room_number=context.room_number if context else None,
            details=dict(details or {}),
        )
        serialized = event.model_dump_json()
        async with self._lock:
            self._events.append(event)
            if len(self._events) > self._max_memory_events:
                self._events = self._events[-self._max_memory_events :]
            if self._log_path is not None:
                self._log_path.parent.mkdir(parents=True, exist_ok=True)
                with self._log_path.open("a", encoding="utf-8") as fh:
                    fh.write(serialized + "\n")
        logger.info("%s", serialized)
        return event

    async def list_events(self, *, event_type: str | None = None) -> list[AuditEvent]:
        async with self._lock:
            if event_type is None:
                return list(self._events)
            return [ev for ev in self._events if ev.event_type == event_type]
