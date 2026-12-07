"""Immutable TrustedContext propagation and isolated server-side session registry."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
import uuid

from src.domain.models import PendingActionRecord

if TYPE_CHECKING:
    from src.app.guards import BudgetTracker


class SessionAccessError(PermissionError):
    """Raised when a session does not exist or belongs to a different trusted guest."""

    def __init__(self, error_code: str, message: str, *, status_code: int = 403) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class TrustedContext:
    """Server-owned immutable identity bound per HTTP request and never writable by guests/LLMs."""

    guest_id: str
    room_number: str
    session_id: str
    request_id: str
    correlation_id: str

    def to_mcp_headers(self, *, execution_phase: str | None = None) -> dict[str, str]:
        headers = {
            "X-Trusted-Guest-Id": self.guest_id,
            "X-Trusted-Room-Number": self.room_number,
            "X-Trusted-Request-Id": self.request_id,
        }
        if execution_phase is not None:
            headers["X-Execution-Phase"] = execution_phase
        return headers


@dataclass(slots=True)
class RequestState:
    """Per-request control state carrying budget tracker, retry guards, and paused approval handle."""

    trusted_context: TrustedContext
    budget_tracker: BudgetTracker
    paused_action: PendingActionRecord | None = None
    paused_message: str | None = None
    paused_specialist: str | None = None
    paused_synthesis_done: bool = False
    terminal_error: BaseException | None = None
    proposal_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    failed_validation_outcomes: dict[tuple[str, str, str], dict[str, str]] = field(default_factory=dict)
    terminal_tool_refusals: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    specialist_read_tools_ok: dict[str, set[str]] = field(default_factory=dict)
    specialist_gated_attempted: set[str] = field(default_factory=set)
    specialist_errors_seen: set[str] = field(default_factory=set)
    parallel_read_outputs: dict[str, str] = field(default_factory=dict)
    validation_attempts: int = 0
    validation_failures: int = 0
    proposals_created: int = 0
    duplicate_retries_blocked: int = 0


@dataclass(slots=True)
class SessionRecord:
    """Server-side session state isolated per (session_id, guest_id, room_number)."""

    session_id: str
    guest_id: str
    room_number: str
    created_at: datetime
    history: list[dict[str, Any]] = field(default_factory=list)


active_trusted_context: ContextVar[TrustedContext | None] = ContextVar(
    "active_trusted_context", default=None
)
active_request_state: ContextVar[RequestState | None] = ContextVar(
    "active_request_state", default=None
)


@contextlib.asynccontextmanager
async def bind_trusted_context(ctx: TrustedContext) -> AsyncIterator[TrustedContext]:
    token = active_trusted_context.set(ctx)
    try:
        yield ctx
    finally:
        active_trusted_context.reset(token)


@contextlib.asynccontextmanager
async def bind_request_state(state: RequestState) -> AsyncIterator[RequestState]:
    ctx_token = active_trusted_context.set(state.trusted_context)
    state_token = active_request_state.set(state)
    try:
        yield state
    finally:
        active_request_state.reset(state_token)
        active_trusted_context.reset(ctx_token)


def require_trusted_context() -> TrustedContext:
    ctx = active_trusted_context.get()
    if ctx is None:
        raise RuntimeError("No active TrustedContext bound for current request.")
    return ctx


class TrustedSessionStore:
    """Thread/async-safe server-side registry mapping session_id -> authenticated (guest_id, room_number)."""

    def __init__(
        self,
        *,
        default_guest_id: str,
        default_room_number: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._default_guest_id = default_guest_id
        self._default_room_number = default_room_number
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sessions: dict[str, SessionRecord] = {}
        self._lock = asyncio.Lock()

    async def create_or_get_session(
        self,
        *,
        session_id: str | None = None,
        trusted_guest_id: str | None = None,
        trusted_room_number: str | None = None,
    ) -> SessionRecord:
        """Creates or fetches a server-bound session without trusting caller identity overrides."""
        sid = session_id or f"sess_{uuid.uuid4().hex[:12]}"
        expected_guest = trusted_guest_id or self._default_guest_id
        expected_room = trusted_room_number or self._default_room_number
        async with self._lock:
            existing = self._sessions.get(sid)
            if existing is not None:
                if existing.guest_id != expected_guest or existing.room_number != expected_room:
                    raise SessionAccessError(
                        "CROSS_SESSION_ACCESS_DENIED",
                        "Session belongs to a different authenticated guest.",
                        status_code=403,
                    )
                return existing
            record = SessionRecord(
                session_id=sid,
                guest_id=expected_guest,
                room_number=expected_room,
                created_at=self._clock(),
            )
            self._sessions[sid] = record
            return record

    async def require_session(
        self,
        *,
        session_id: str,
        expected_guest_id: str,
    ) -> SessionRecord:
        async with self._lock:
            record = self._sessions.get(session_id)
            if record is None:
                raise SessionAccessError(
                    "SESSION_NOT_FOUND",
                    f"Session {session_id!r} was not found.",
                    status_code=404,
                )
            if record.guest_id != expected_guest_id:
                raise SessionAccessError(
                    "CROSS_SESSION_ACCESS_DENIED",
                    "Authenticated guest cannot access another guest's session.",
                    status_code=403,
                )
            return record

    async def append_event(
        self,
        *,
        session_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        async with self._lock:
            record = self._sessions.get(session_id)
            if record is None:
                return
            record.history.append({
                "timestamp": self._clock().isoformat(),
                "role": role,
                "content": content,
                "metadata": dict(metadata or {}),
            })

    async def get_history(self, *, session_id: str, expected_guest_id: str) -> list[dict[str, Any]]:
        record = await self.require_session(session_id=session_id, expected_guest_id=expected_guest_id)
        async with self._lock:
            return list(record.history)
