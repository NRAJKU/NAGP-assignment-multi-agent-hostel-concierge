"""ADK App, Runner, InMemorySessionService, and approval-boundary runtime orchestration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any
import uuid

from google.adk.apps import App, ResumabilityConfig
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from src.agents.orchestrator import build_orchestrator_agent
from src.agents.specialists import build_booking_specialist, build_kitchen_specialist
from src.app.approval_manager import ApprovalManager
from src.app.audit import AuditLogger
from src.app.config import AppSettings
from src.app.context import (
    RequestState,
    TrustedContext,
    active_request_state,
    bind_request_state,
)
from src.app.guards import BudgetExceededError, BudgetTracker, GuardSecurityError, ToolAuthorizationGuard
from src.mcp_server.client import mcp_client_context_headers

logger = logging.getLogger(__name__)
ADK_APP_NAME = "sunrise_hostel_concierge"


@dataclass(frozen=True, slots=True)
class AgentModels:
    """Optional per-agent model overrides (Gemini model IDs in prod, BaseLlm stubs in tests)."""

    orchestrator: str | BaseLlm | None = None
    booking_specialist: str | BaseLlm | None = None
    kitchen_specialist: str | BaseLlm | None = None


class ConciergeAgentRuntime:
    """Manages ADK App/Runner/SessionService lifecycle and executes guest chat turns."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        mcp_url: str,
        approval_manager: ApprovalManager,
        audit_logger: AuditLogger,
        agent_models: AgentModels | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._approval_manager = approval_manager
        self._audit_logger = audit_logger
        self._tool_guard = ToolAuthorizationGuard(audit_logger=audit_logger)
        models = agent_models or AgentModels()

        self.booking_specialist, self.booking_toolset = build_booking_specialist(
            settings=settings,
            mcp_url=mcp_url,
            approval_manager=approval_manager,
            audit_logger=audit_logger,
            tool_guard=self._tool_guard,
            model=models.booking_specialist,
            clock=clock,
        )
        self.kitchen_specialist, self.kitchen_toolset = build_kitchen_specialist(
            settings=settings,
            mcp_url=mcp_url,
            approval_manager=approval_manager,
            audit_logger=audit_logger,
            tool_guard=self._tool_guard,
            model=models.kitchen_specialist,
            clock=clock,
        )
        self.orchestrator = build_orchestrator_agent(
            settings=settings,
            booking_specialist=self.booking_specialist,
            kitchen_specialist=self.kitchen_specialist,
            audit_logger=audit_logger,
            tool_guard=self._tool_guard,
            model=models.orchestrator,
            clock=clock,
        )
        self.app = App(
            name=ADK_APP_NAME,
            root_agent=self.orchestrator,
            resumability_config=ResumabilityConfig(is_resumable=True),
        )
        self.session_service = InMemorySessionService()
        self.runner = Runner(app=self.app, session_service=self.session_service)
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def _lock_for_session(self, session_id: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._session_locks[session_id] = lock
            return lock

    async def _ensure_adk_session(self, *, guest_id: str, session_id: str):
        session = await self.session_service.get_session(
            app_name=ADK_APP_NAME,
            user_id=guest_id,
            session_id=session_id,
        )
        if session is None:
            session = await self.session_service.create_session(
                app_name=ADK_APP_NAME,
                user_id=guest_id,
                session_id=session_id,
            )
        return session

    async def sync_approval_decision(
        self,
        *,
        session_id: str,
        guest_id: str,
        action_id: str,
        status: str,
        message: str,
    ) -> None:
        """Records the out-of-band approval outcome in ADK session history for follow-up turns."""
        lock = await self._lock_for_session(session_id)
        async with lock:
            session = await self.session_service.get_session(
                app_name=ADK_APP_NAME,
                user_id=guest_id,
                session_id=session_id,
            )
            if session is None:
                return
            inv_id = f"approval_{uuid.uuid4().hex[:10]}"
            notice_text = f"[Approval update for action {action_id} ({status})]: {message}"
            user_notice = Event(
                invocation_id=inv_id,
                author="user",
                content=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=notice_text)],
                ),
            )
            ack_event = Event(
                invocation_id=inv_id,
                author=self.orchestrator.name,
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=message)],
                ),
            )
            await self.session_service.append_event(session=session, event=user_notice)
            await self.session_service.append_event(session=session, event=ack_event)

    async def run_chat_turn(
        self,
        message: str,
        trusted_context: TrustedContext,
        budget_tracker: BudgetTracker,
        _approval_manager: ApprovalManager,
    ) -> dict[str, Any]:
        """Executes one guest chat turn through the ADK OrchestratorAgent."""
        existing_state = active_request_state.get()
        if existing_state is None or existing_state.trusted_context.request_id != trusted_context.request_id:
            req_state = RequestState(trusted_context=trusted_context, budget_tracker=budget_tracker)
            async with bind_request_state(req_state):
                return await self._run_chat_turn_bound(message, req_state)
        return await self._run_chat_turn_bound(message, existing_state)

    async def _repair_incomplete_session_history(
        self,
        *,
        session_id: str,
        guest_id: str,
        exc: BaseException,
    ) -> None:
        """Repairs any unmatched FunctionCalls and closes interrupted turns once via ADK SessionService."""
        session = await self.session_service.get_session(
            app_name=ADK_APP_NAME,
            user_id=guest_id,
            session_id=session_id,
        )
        if session is None or not session.events:
            return

        if isinstance(exc, BudgetExceededError):
            safe_code = exc.error_code
            safe_msg = exc.message
        elif isinstance(exc, GuardSecurityError):
            safe_code = exc.error_code
            safe_msg = exc.message
        else:
            safe_code = "INTERNAL_TURN_ERROR"
            safe_msg = "An internal error interrupted this request."

        answered_ids: set[str] = set()
        answered_unnamed: set[str] = set()
        for ev in session.events:
            for fr in ev.get_function_responses():
                if fr.id:
                    answered_ids.add(fr.id)
                elif fr.name:
                    answered_unnamed.add(fr.name)

        unmatched_by_group: dict[tuple[str, str | None], list[types.FunctionCall]] = {}
        for ev in session.events:
            for fc in ev.get_function_calls():
                is_answered = (fc.id in answered_ids) if fc.id else ((fc.name or "") in answered_unnamed)
                if not is_answered:
                    unmatched_by_group.setdefault((ev.invocation_id, ev.branch), []).append(fc)

        for (inv_id, branch), calls in unmatched_by_group.items():
            fr_parts: list[types.Part] = []
            for fc in calls:
                part = types.Part.from_function_response(
                    name=fc.name or "unknown_tool",
                    response={"status": "error", "error_code": safe_code, "message": safe_msg},
                )
                if part.function_response is not None:
                    part.function_response.id = fc.id
                fr_parts.append(part)
            fr_event = Event(
                invocation_id=inv_id,
                author=self.orchestrator.name,
                branch=branch,
                content=types.Content(role="user", parts=fr_parts),
            )
            await self.session_service.append_event(session=session, event=fr_event)

        refreshed = await self.session_service.get_session(
            app_name=ADK_APP_NAME,
            user_id=guest_id,
            session_id=session_id,
        )
        if refreshed is None or not refreshed.events:
            return
        last_content_ev = next(
            (ev for ev in reversed(refreshed.events) if ev.content is not None and ev.content.parts),
            None,
        )
        if last_content_ev is not None and last_content_ev.content is not None and last_content_ev.content.role == "user":
            closing_event = Event(
                invocation_id=last_content_ev.invocation_id,
                author=self.orchestrator.name,
                branch=last_content_ev.branch,
                content=types.Content(role="model", parts=[types.Part.from_text(text=safe_msg)]),
            )
            await self.session_service.append_event(session=refreshed, event=closing_event)

    async def _run_chat_turn_bound(self, message: str, req_state: RequestState) -> dict[str, Any]:
        ctx = req_state.trusted_context
        header_token = mcp_client_context_headers.set(ctx.to_mcp_headers())
        session_lock = await self._lock_for_session(ctx.session_id)
        final_text = ""
        error_text: str | None = None

        try:
            async with session_lock:
                await self._ensure_adk_session(guest_id=ctx.guest_id, session_id=ctx.session_id)
                user_msg = types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=message)],
                )
                try:
                    async for event in self.runner.run_async(
                        user_id=ctx.guest_id,
                        session_id=ctx.session_id,
                        new_message=user_msg,
                    ):
                        if req_state.terminal_error is not None:
                            raise req_state.terminal_error
                        if event.error_message:
                            error_text = event.error_message
                        if event.content and event.content.parts:
                            text_parts = [
                                part.text
                                for part in event.content.parts
                                if getattr(part, "text", None) and not getattr(part, "thought", False)
                            ]
                            if text_parts:
                                final_text = "\n".join(text_parts)
                except Exception as exc:
                    target_exc = req_state.terminal_error or exc
                    await self._repair_incomplete_session_history(
                        session_id=ctx.session_id,
                        guest_id=ctx.guest_id,
                        exc=target_exc,
                    )
                    raise target_exc from None
        finally:
            mcp_client_context_headers.reset(header_token)

        if req_state.terminal_error is not None:
            raise req_state.terminal_error

        if req_state.paused_action is not None:
            pa = req_state.paused_action
            base_paused = req_state.paused_message or pa.proposal_summary
            if req_state.parallel_read_outputs:
                synthesized = final_text.strip()
                if synthesized and req_state.paused_synthesis_done:
                    combined = synthesized
                    if pa.action_id not in combined:
                        combined = f"{combined}\n\n{base_paused}"
                else:
                    combined = "\n\n".join(
                        [*req_state.parallel_read_outputs.values(), base_paused]
                    )
            else:
                combined = base_paused
            return {
                "status": "awaiting_approval",
                "session_id": ctx.session_id,
                "request_id": ctx.request_id,
                "guest_id": ctx.guest_id,
                "room_number": ctx.room_number,
                "action_id": pa.action_id,
                "proposal_summary": pa.proposal_summary,
                "proposal": pa.proposal_details,
                "expires_at": pa.expires_at.isoformat(),
                "message": combined,
            }

        reply = final_text.strip() or (error_text or "Unable to produce a concierge response.")
        return {
            "status": "ok",
            "session_id": ctx.session_id,
            "request_id": ctx.request_id,
            "guest_id": ctx.guest_id,
            "room_number": ctx.room_number,
            "message": reply,
        }

    async def close(self) -> None:
        """Closes ADK Runner and MCP toolsets safely on application shutdown."""
        for resource in (self.runner, self.booking_toolset, self.kitchen_toolset):
            try:
                await resource.close()
            except Exception:  # pragma: no cover - defensive shutdown cleanup
                logger.debug("Ignoring cleanup exception closing %r", resource, exc_info=True)
