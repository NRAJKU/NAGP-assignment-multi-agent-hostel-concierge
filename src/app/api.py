"""FastAPI Trusted Application Host managing lifecycle, context, approvals, budgets, and endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime
import os
import socket
import time
from typing import Any, Literal
import uuid

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
import uvicorn

from src.agents.runtime import AgentModels, ConciergeAgentRuntime
from src.app.approval_manager import ApprovalError, ApprovalManager
from src.app.audit import AuditLogger
from src.app.config import AppSettings
from src.app.context import (
    RequestState,
    SessionAccessError,
    TrustedContext,
    TrustedSessionStore,
    bind_request_state,
)
from src.app.guards import (
    BudgetExceededError,
    BudgetTracker,
    GuardSecurityError,
    RoomIsolationGuard,
)
from src.domain.repository import SQLiteConciergeRepository
from src.mcp_server.security import FORBIDDEN_MODEL_ARG_KEYS
from src.mcp_server.server import create_mcp_asgi_app

TurnHandler = Callable[
    [str, TrustedContext, BudgetTracker, ApprovalManager],
    Awaitable[dict[str, Any]],
]


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    session_id: str | None = Field(default=None, min_length=1, max_length=64)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    session_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=4000)


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    session_id: str = Field(min_length=1, max_length=64)
    decision: Literal["approve", "reject", "cancel"]


@dataclass(slots=True)
class AppContainer:
    settings: AppSettings
    repository: SQLiteConciergeRepository
    session_store: TrustedSessionStore
    audit_logger: AuditLogger
    approval_manager: ApprovalManager
    room_guard: RoomIsolationGuard
    mcp_url: str
    agent_runtime: ConciergeAgentRuntime | None = None
    is_ready: bool = False


def _reserve_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _build_budget_snapshot(budget_tracker: BudgetTracker, req_state: RequestState) -> dict[str, int]:
    """Combines budget counters with non-breaking validation/proposal telemetry counts."""
    return {
        **await budget_tracker.snapshot(),
        "validation_attempts": req_state.validation_attempts,
        "validation_failures": req_state.validation_failures,
        "proposals_created": req_state.proposals_created,
        "duplicate_retries_blocked": req_state.duplicate_retries_blocked,
    }


async def _default_phase4_turn_handler(
    message: str,
    trusted_context: TrustedContext,
    _budget_tracker: BudgetTracker,
    _approval_manager: ApprovalManager,
) -> dict[str, Any]:
    return {
        "status": "ok",
        "session_id": trusted_context.session_id,
        "request_id": trusted_context.request_id,
        "guest_id": trusted_context.guest_id,
        "room_number": trusted_context.room_number,
        "message": (
            f"Trusted application host received turn for room {trusted_context.room_number}: "
            f"{message}"
        ),
    }


def create_app(
    *,
    settings: AppSettings,
    manage_mcp_server: bool = True,
    principal_resolver: Callable[[Request], tuple[str, str]] | None = None,
    turn_handler: TurnHandler | None = None,
    agent_models: AgentModels | None = None,
    clock: Callable[[], datetime] | None = None,
    epoch_clock: Callable[[], float] | None = None,
) -> FastAPI:
    """Builds the Trusted Application Host FastAPI app with full lifespan resource management."""
    now_fn = clock or (lambda: datetime.now(UTC))
    epoch_fn = epoch_clock or time.time
    resolve_principal = principal_resolver or (
        lambda _req: (settings.default_guest_id, settings.default_room_number)
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        repo = SQLiteConciergeRepository(db_path=settings.db_path, data_dir=settings.data_dir)
        await repo.initialize(seed_if_empty=True)
        audit_logger = AuditLogger(log_path=settings.audit_log_path, clock=now_fn)
        session_store = TrustedSessionStore(
            default_guest_id=settings.default_guest_id,
            default_room_number=settings.default_room_number,
            clock=now_fn,
        )
        room_guard = RoomIsolationGuard(audit_logger=audit_logger)

        mcp_uvicorn_server: uvicorn.Server | None = None
        mcp_task: asyncio.Task[None] | None = None
        effective_mcp_url = settings.mcp_url

        if manage_mcp_server:
            _, mcp_asgi, _ = create_mcp_asgi_app(
                repository=repo,
                security_config=settings.to_mcp_security_config(),
                clock=now_fn,
                epoch_clock=epoch_fn,
                manage_repository_lifespan=False,
            )
            port = _reserve_loopback_port()
            effective_mcp_url = f"http://127.0.0.1:{port}/mcp"
            mcp_uvicorn_server = uvicorn.Server(
                uvicorn.Config(
                    mcp_asgi,
                    host="127.0.0.1",
                    port=port,
                    log_level="warning",
                    lifespan="on",
                )
            )
            mcp_task = asyncio.create_task(mcp_uvicorn_server.serve())
            while not mcp_uvicorn_server.started:
                if mcp_task.done():
                    mcp_task.result()
                await asyncio.sleep(0.02)

        approval_manager = ApprovalManager(
            settings=settings,
            repository=repo,
            session_store=session_store,
            audit_logger=audit_logger,
            mcp_url_provider=lambda: effective_mcp_url,
            clock=now_fn,
            epoch_clock=epoch_fn,
        )
        await approval_manager.reconcile_on_startup()

        agent_runtime: ConciergeAgentRuntime | None = None
        if turn_handler is None:
            agent_runtime = ConciergeAgentRuntime(
                settings=settings,
                mcp_url=effective_mcp_url,
                approval_manager=approval_manager,
                audit_logger=audit_logger,
                agent_models=agent_models,
                clock=now_fn,
            )

        container = AppContainer(
            settings=settings,
            repository=repo,
            session_store=session_store,
            audit_logger=audit_logger,
            approval_manager=approval_manager,
            room_guard=room_guard,
            mcp_url=effective_mcp_url,
            agent_runtime=agent_runtime,
            is_ready=True,
        )
        app.state.container = container
        try:
            yield
        finally:
            container.is_ready = False
            if agent_runtime is not None:
                await agent_runtime.close()
            if mcp_uvicorn_server is not None and mcp_task is not None:
                mcp_uvicorn_server.should_exit = True
                await mcp_task
            await repo.close()

    app = FastAPI(title="Sunrise Hostel Concierge Host", lifespan=lifespan)

    def _get_container() -> AppContainer:
        container: AppContainer | None = getattr(app.state, "container", None)
        if container is None or not container.is_ready:
            raise HTTPException(status_code=503, detail={"error_code": "NOT_READY", "message": "Service not ready."})
        return container

    async def _reject_payload_identity_overrides(
        body_model: BaseModel,
        *,
        container: AppContainer,
        context: TrustedContext | None,
    ) -> None:
        extras = getattr(body_model, "__pydantic_extra__", None) or {}
        forbidden = sorted(k for k in extras if k in FORBIDDEN_MODEL_ARG_KEYS)
        if forbidden:
            await container.audit_logger.emit(
                "SECURITY_IDENTITY_OVERRIDE_BLOCKED",
                context=context,
                details={"source": "http_payload", "rejected_keys": forbidden},
            )
            raise GuardSecurityError(
                "IDENTITY_OVERRIDE_BLOCKED",
                f"Request payload cannot supply or override protected keys: {forbidden}.",
                status_code=403,
            )

    @app.exception_handler(GuardSecurityError)
    async def _handle_guard_error(_req: Request, exc: GuardSecurityError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"status": "error", "error_code": exc.error_code, "message": exc.message},
        )

    @app.exception_handler(SessionAccessError)
    async def _handle_session_error(_req: Request, exc: SessionAccessError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"status": "error", "error_code": exc.error_code, "message": exc.message},
        )

    @app.exception_handler(ApprovalError)
    async def _handle_approval_error(_req: Request, exc: ApprovalError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"status": "error", "error_code": exc.error_code, "message": exc.message},
        )

    @app.exception_handler(BudgetExceededError)
    async def _handle_budget_error(_req: Request, exc: BudgetExceededError) -> JSONResponse:
        return JSONResponse(
            status_code=429,
            content={
                "status": "limit_reached",
                "error_code": exc.error_code,
                "dimension": exc.dimension,
                "message": exc.message,
            },
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "sunrise-hostel-concierge"}

    @app.get("/ready")
    async def ready() -> JSONResponse:
        container: AppContainer | None = getattr(app.state, "container", None)
        if container is None or not container.is_ready:
            return JSONResponse(status_code=503, content={"status": "not_ready", "db_ok": False})
        try:
            db_ok = await container.repository.ping()
        except Exception:
            db_ok = False
        if not db_ok:
            return JSONResponse(status_code=503, content={"status": "not_ready", "db_ok": False})
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "db_ok": True, "mcp_url": container.mcp_url},
        )

    @app.post("/api/v1/sessions")
    async def create_session(payload: CreateSessionRequest, request: Request) -> dict[str, Any]:
        container = _get_container()
        guest_id, room_number = resolve_principal(request)
        req_id = f"req_{uuid.uuid4().hex[:12]}"
        temp_ctx = TrustedContext(
            guest_id=guest_id,
            room_number=room_number,
            session_id=payload.session_id or "pending",
            request_id=req_id,
            correlation_id=request.headers.get("x-correlation-id") or req_id,
        )
        await _reject_payload_identity_overrides(payload, container=container, context=temp_ctx)
        session = await container.session_store.create_or_get_session(
            session_id=payload.session_id,
            trusted_guest_id=guest_id,
            trusted_room_number=room_number,
        )
        return {
            "session_id": session.session_id,
            "guest_id": session.guest_id,
            "room_number": session.room_number,
            "created_at": session.created_at.isoformat(),
        }

    @app.get("/api/v1/sessions/{session_id}")
    async def get_session(session_id: str, request: Request) -> dict[str, Any]:
        container = _get_container()
        guest_id, room_number = resolve_principal(request)
        session = await container.session_store.require_session(
            session_id=session_id,
            expected_guest_id=guest_id,
        )
        active_pa = await container.repository.get_active_pending_action_for_session(session_id)
        history = await container.session_store.get_history(session_id=session_id, expected_guest_id=guest_id)
        return {
            "session_id": session.session_id,
            "guest_id": guest_id,
            "room_number": room_number,
            "state": active_pa.state.value if active_pa is not None else "IDLE",
            "pending_action": active_pa.model_dump(mode="json") if active_pa is not None else None,
            "history": history,
        }

    @app.get("/api/v1/approvals/{action_id}")
    async def get_approval(action_id: str, session_id: str, request: Request) -> dict[str, Any]:
        container = _get_container()
        guest_id, room_number = resolve_principal(request)
        req_id = f"req_{uuid.uuid4().hex[:12]}"
        ctx = TrustedContext(
            guest_id=guest_id,
            room_number=room_number,
            session_id=session_id,
            request_id=req_id,
            correlation_id=request.headers.get("x-correlation-id") or req_id,
        )
        pa = await container.approval_manager.get_action_for_guest(action_id=action_id, trusted_context=ctx)
        return {"pending_action": pa.model_dump(mode="json")}

    @app.post("/api/v1/approvals/{action_id}")
    async def decide_approval(
        action_id: str,
        payload: ApprovalDecisionRequest,
        request: Request,
    ) -> dict[str, Any]:
        container = _get_container()
        guest_id, room_number = resolve_principal(request)
        req_id = f"req_{uuid.uuid4().hex[:12]}"
        ctx = TrustedContext(
            guest_id=guest_id,
            room_number=room_number,
            session_id=payload.session_id,
            request_id=req_id,
            correlation_id=request.headers.get("x-correlation-id") or req_id,
        )
        await _reject_payload_identity_overrides(payload, container=container, context=ctx)
        await container.session_store.require_session(
            session_id=payload.session_id,
            expected_guest_id=guest_id,
        )
        outcome = await container.approval_manager.decide_action(
            action_id=action_id,
            decision=payload.decision,
            trusted_context=ctx,
        )
        if container.agent_runtime is not None:
            await container.agent_runtime.sync_approval_decision(
                session_id=payload.session_id,
                guest_id=guest_id,
                action_id=outcome.action_id,
                status=outcome.status,
                message=outcome.message,
            )
        return {
            "status": outcome.status,
            "action_id": outcome.action_id,
            "message": outcome.message,
            "idempotent_replay": outcome.idempotent_replay,
            "error_code": outcome.error_code,
            "execution_result": outcome.execution_result,
            "pending_action": outcome.pending_action.model_dump(mode="json"),
        }

    @app.post("/api/v1/chat")
    async def chat(payload: ChatRequest, request: Request) -> dict[str, Any]:
        container = _get_container()
        guest_id, room_number = resolve_principal(request)
        req_id = f"req_{uuid.uuid4().hex[:12]}"
        ctx = TrustedContext(
            guest_id=guest_id,
            room_number=room_number,
            session_id=payload.session_id,
            request_id=req_id,
            correlation_id=request.headers.get("x-correlation-id") or req_id,
        )
        await _reject_payload_identity_overrides(payload, container=container, context=ctx)

        session = await container.session_store.create_or_get_session(
            session_id=payload.session_id,
            trusted_guest_id=guest_id,
            trusted_room_number=room_number,
        )
        budget_tracker = BudgetTracker(
            config=container.settings.budgets,
            audit_logger=container.audit_logger,
            context=ctx,
        )
        req_state = RequestState(trusted_context=ctx, budget_tracker=budget_tracker)

        await container.audit_logger.emit(
            "REQUEST_STARTED",
            context=ctx,
            details={"endpoint": "/api/v1/chat"},
        )
        await container.session_store.append_event(
            session_id=session.session_id,
            role="user",
            content=payload.message,
            metadata={"request_id": req_id},
        )

        async with bind_request_state(req_state):
            paused = await container.approval_manager.handle_paused_chat_turn(
                message=payload.message,
                trusted_context=ctx,
            )
            if (
                paused is not None
                and paused.action_id
                and paused.status in {"cancelled", "expired"}
                and container.agent_runtime is not None
            ):
                await container.agent_runtime.sync_approval_decision(
                    session_id=session.session_id,
                    guest_id=guest_id,
                    action_id=paused.action_id,
                    status=paused.status,
                    message=paused.message,
                )
            if paused is not None and not paused.unlocked:
                await container.audit_logger.emit(
                    "REQUEST_COMPLETED",
                    context=ctx,
                    details={"status": paused.status, "action_id": paused.action_id},
                )
                return {
                    "status": paused.status,
                    "session_id": session.session_id,
                    "action_id": paused.action_id,
                    "message": paused.message,
                    "proposal_summary": paused.proposal_summary,
                    "expires_at": paused.expires_at.isoformat() if paused.expires_at else None,
                    "budget_snapshot": await budget_tracker.snapshot(),
                }

            await container.room_guard.check_text(text=payload.message, context=ctx)

            try:
                effective_turn_handler = (
                    turn_handler
                    if turn_handler is not None
                    else (
                        container.agent_runtime.run_chat_turn
                        if container.agent_runtime is not None
                        else _default_phase4_turn_handler
                    )
                )
                response_data = await effective_turn_handler(
                    payload.message,
                    ctx,
                    budget_tracker,
                    container.approval_manager,
                )
            except BudgetExceededError as exc:
                await container.audit_logger.emit(
                    "REQUEST_COMPLETED",
                    context=ctx,
                    details={"status": "limit_reached", "dimension": exc.dimension},
                )
                return {
                    "status": "limit_reached",
                    "session_id": session.session_id,
                    "error_code": exc.error_code,
                    "dimension": exc.dimension,
                    "message": exc.message,
                    "budget_snapshot": await _build_budget_snapshot(budget_tracker, req_state),
                }

        await container.session_store.append_event(
            session_id=session.session_id,
            role="assistant",
            content=str(response_data.get("message") or ""),
            metadata={"status": response_data.get("status"), "request_id": req_id},
        )
        await container.audit_logger.emit(
            "REQUEST_COMPLETED",
            context=ctx,
            details={"status": response_data.get("status", "ok")},
        )
        return {
            **response_data,
            "budget_snapshot": await _build_budget_snapshot(budget_tracker, req_state),
        }

    return app


def create_app_from_env() -> FastAPI:
    """Loads environment configuration (.env supported) and builds the runnable FastAPI host."""
    load_dotenv()
    settings = AppSettings.from_env()
    manage_mcp = os.environ.get("CONCIERGE_MANAGE_MCP_SERVER", "true").strip().lower() not in {
        "0",
        "false",
        "no",
    }
    return create_app(settings=settings, manage_mcp_server=manage_mcp)


def main() -> None:
    """Runnable entry point for the Sunrise Hostel Concierge Trusted Application Host."""
    load_dotenv()
    host = os.environ.get("CONCIERGE_HOST", "127.0.0.1")
    port = int(os.environ.get("CONCIERGE_PORT", "8000"))
    uvicorn.run(create_app_from_env(), host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
