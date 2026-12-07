"""Durable Human-in-the-Loop ApprovalManager with pause/resume, MCP grants, and recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import time
from typing import Any, Literal
import uuid

from src.app.audit import AuditLogger
from src.app.config import AppSettings
from src.app.context import TrustedContext, TrustedSessionStore
from src.app.guards import ApprovalExecutionBudget, BudgetTracker, ToolAuthorizationGuard
from src.domain.models import (
    DomainError,
    PendingActionRecord,
    PendingActionState,
    compute_payload_hash,
)
from src.domain.repository import SQLiteConciergeRepository
from src.mcp_server.client import SpecialistMcpClient
from src.mcp_server.security import (
    GRANT_AUDIENCE,
    GRANT_ISSUER,
    ApprovalGrantPayload,
    SpecialistName,
    mint_approval_grant_token,
)

TOOL_OWNER_SPECIALIST: dict[str, SpecialistName] = {
    "request_booking_action": "booking_specialist",
    "place_kitchen_order": "kitchen_specialist",
}

TERMINAL_DOMAIN_ERROR_CODES: frozenset[str] = frozenset({
    "BOOKING_NOT_FOUND",
    "ALREADY_CHECKED_IN",
    "ALREADY_CHECKED_OUT",
    "CHECKOUT_BEFORE_CHECKIN",
    "GUEST_NOT_CHECKED_IN",
    "KITCHEN_CLOSED",
    "OUT_OF_STOCK",
    "INSUFFICIENT_STOCK",
})


def sanitize_validation_diagnostic(error_code: Any, message: Any) -> str | None:
    """Maps validation errors to safe non-PII, non-secret audit diagnostics."""
    code = str(error_code or "").strip()
    msg = str(message or "").lower()
    if not code:
        return None
    if code == "INVALID_BOOKING_ACTION":
        if "requested_time" in msg:
            return "requested_time failed 24h HH:MM format check"
        if "target_date" in msg:
            return "target_date failed YYYY-MM-DD format check"
        if "precede" in msg:
            return "target_date precedes booking check_in_date"
        if "after checkout" in msg:
            return "target_date exceeds booking check_out_date"
        return "booking action arguments failed domain validation"
    mapping = {
        "ALREADY_CHECKED_IN": "booking status is already checked-in",
        "ALREADY_CHECKED_OUT": "booking status is already checked-out",
        "CHECKOUT_BEFORE_CHECKIN": "checkout disallowed before check-in",
        "BOOKING_NOT_FOUND": "no matching booking for trusted guest and room",
        "KITCHEN_CLOSED": "kitchen is outside configured operating hours",
        "OUT_OF_STOCK": "requested menu item has zero stock",
        "INSUFFICIENT_STOCK": "requested quantity exceeds available stock",
        "ITEM_NOT_FOUND": "requested menu item not found",
        "AMBIGUOUS_ITEM": "requested menu query matched multiple items",
        "GUEST_NOT_CHECKED_IN": "kitchen orders require checked-in booking status",
        "INVALID_TIME_FORMAT": "time parameter failed 24h HH:MM format check",
        "EMPTY_ORDER": "order requires at least one item",
    }
    return mapping.get(code, f"validation failed with error_code={code}")

logger = logging.getLogger(__name__)
_CHAT_CANCEL_PHRASES: frozenset[str] = frozenset({"cancel", "cancel action", "abort"})
_SAFE_EXECUTION_ERROR_MSG = (
    "Execution failed before confirmation was received. Please verify your status or retry."
)


class ApprovalError(RuntimeError):
    """Structured HTTP-mappable error raised by ApprovalManager."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


@dataclass(frozen=True, slots=True)
class ProposalOutcome:
    status: Literal["awaiting_approval", "validation_error"]
    pending_action: PendingActionRecord | None = None
    proposal: dict[str, Any] | None = None
    error_code: str | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class PausedTurnOutcome:
    unlocked: bool
    status: Literal["awaiting_approval", "expired", "cancelled"]
    message: str
    action_id: str | None = None
    proposal_summary: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DecisionOutcome:
    status: Literal["completed", "rejected", "cancelled", "failed"]
    action_id: str
    message: str
    pending_action: PendingActionRecord
    execution_result: dict[str, Any] | None = None
    error_code: str | None = None
    idempotent_replay: bool = False


def canonicalize_gated_tool_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Canonicalizes tool arguments to match the MCP server's payload_hash computation."""
    if tool_name == "request_booking_action":
        return {
            "action": arguments["action"],
            "requested_time": arguments.get("requested_time"),
            "target_date": arguments.get("target_date"),
            "notes": arguments.get("notes"),
        }
    if tool_name == "place_kitchen_order":
        return {
            "items": [
                {"item_id_or_name": item["item_id_or_name"], "quantity": int(item["quantity"])}
                for item in arguments["items"]
            ],
            "special_instructions": arguments.get("special_instructions"),
        }
    raise ValueError(f"Unsupported approval-gated tool: {tool_name!r}")


class ApprovalManager:
    """Owns validation-phase MCP proposals, durable pause/resume, grant minting, and execution."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        repository: SQLiteConciergeRepository,
        session_store: TrustedSessionStore,
        audit_logger: AuditLogger,
        mcp_url_provider: Callable[[], str] | None = None,
        clock: Callable[[], datetime] | None = None,
        epoch_clock: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        self._repo = repository
        self._sessions = session_store
        self._audit = audit_logger
        self._mcp_url_provider = mcp_url_provider or (lambda: settings.mcp_url)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._epoch_clock = epoch_clock or time.time
        self._tool_guard = ToolAuthorizationGuard(audit_logger=audit_logger)
        self._action_locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def _lock_for(self, action_id: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._action_locks.get(action_id)
            if lock is None:
                lock = asyncio.Lock()
                self._action_locks[action_id] = lock
            return lock

    def _specialist_client(self, specialist_name: SpecialistName) -> SpecialistMcpClient:
        return SpecialistMcpClient(
            specialist_name=specialist_name,
            mcp_url=self._mcp_url_provider(),
            specialist_secret=self._settings.secret_for_specialist(specialist_name),
            host_id=self._settings.configured_host_id,
        )

    async def propose_action(
        self,
        *,
        tool_name: str,
        tool_arguments: dict[str, Any],
        trusted_context: TrustedContext,
        budget_tracker: BudgetTracker,
        invocation_id: str | None = None,
    ) -> ProposalOutcome:
        """Validates an approval-gated tool call over MCP and persists a PendingAction on success."""
        if tool_name not in self._settings.approval_gated_tools or tool_name not in TOOL_OWNER_SPECIALIST:
            raise ApprovalError(400, "UNSUPPORTED_GATED_TOOL", f"Tool {tool_name!r} is not approval-gated.")

        owning_specialist = TOOL_OWNER_SPECIALIST[tool_name]
        await self._tool_guard.validate_call(
            agent_name=owning_specialist,
            tool_name=tool_name,
            arguments=tool_arguments,
            context=trusted_context,
        )
        canonical_args = canonicalize_gated_tool_arguments(tool_name, tool_arguments)
        payload_hash = compute_payload_hash(canonical_args)

        await budget_tracker.consume_tool_call(owning_specialist, tool_name)

        existing_active = await self._repo.get_active_pending_action_for_session(trusted_context.session_id)
        if existing_active is not None:
            now = self._clock()
            if existing_active.state == PendingActionState.PENDING_APPROVAL and now > existing_active.expires_at:
                await self._repo.transition_pending_action(
                    existing_active.action_id,
                    to_state=PendingActionState.EXPIRED,
                    guest_id=existing_active.guest_id,
                    session_id=existing_active.session_id,
                    now=now,
                )
            else:
                raise ApprovalError(
                    409,
                    "SESSION_ALREADY_PAUSED",
                    f"Session already has active pending action {existing_active.action_id}.",
                )

        await self._audit.emit(
            "MCP_TOOL_CALLED",
            context=trusted_context,
            details={
                "agent_name": owning_specialist,
                "tool_name": tool_name,
                "execution_phase": "validate",
                "payload_hash": payload_hash,
            },
        )
        client = self._specialist_client(owning_specialist)
        async with client.connect(context_headers=trusted_context.to_mcp_headers(execution_phase="validate")) as session:
            mcp_result = await session.call_tool(tool_name, canonical_args)

        mcp_status = mcp_result.get("status")
        mcp_error_code = mcp_result.get("error_code")
        mcp_message = mcp_result.get("message")
        is_proposal_ready = mcp_status == "proposal_ready"
        await self._audit.emit(
            "MCP_TOOL_RESULT",
            context=trusted_context,
            details={
                "agent_name": owning_specialist,
                "tool_name": tool_name,
                "execution_phase": "validate",
                "payload_hash": payload_hash,
                "validation_outcome": "proposal_ready" if is_proposal_ready else "validation_error",
                "status": mcp_status,
                "error_code": mcp_error_code,
                "error_reason": (
                    None
                    if is_proposal_ready
                    else sanitize_validation_diagnostic(mcp_error_code, mcp_message)
                ),
            },
        )
        if not is_proposal_ready:
            return ProposalOutcome(
                status="validation_error",
                error_code=str(mcp_error_code or "VALIDATION_FAILED"),
                message=str(mcp_message or "Action validation failed."),
            )

        proposal = dict(mcp_result.get("proposal") or {})
        now = self._clock()
        action_id = f"act_{uuid.uuid4().hex[:12]}"
        idempotency_key = f"idem_{action_id}_{payload_hash.split(':', 1)[-1][:16]}"
        summary = str(proposal.get("summary") or f"Pending {tool_name} action")
        record = PendingActionRecord(
            action_id=action_id,
            idempotency_key=idempotency_key,
            session_id=trusted_context.session_id,
            request_id=trusted_context.request_id,
            invocation_id=invocation_id,
            guest_id=trusted_context.guest_id,
            room_number=trusted_context.room_number,
            owning_specialist=owning_specialist,
            tool_name=tool_name,
            tool_arguments=canonical_args,
            proposal_summary=summary,
            proposal_details=proposal,
            payload_hash=payload_hash,
            budget_snapshot=await budget_tracker.snapshot(),
            execution_attempts=0,
            state=PendingActionState.PENDING_APPROVAL,
            created_at=now,
            expires_at=now + timedelta(seconds=self._settings.approval_ttl_seconds),
        )
        await self._repo.create_pending_action(record)
        await self._sessions.append_event(
            session_id=trusted_context.session_id,
            role="system",
            content=f"Approval requested ({action_id}): {summary}",
            metadata={"action_id": action_id, "state": PendingActionState.PENDING_APPROVAL.value},
        )
        await self._audit.emit(
            "APPROVAL_REQUESTED",
            context=trusted_context,
            details={
                "action_id": action_id,
                "tool_name": tool_name,
                "payload_hash": payload_hash,
                "budget_snapshot": record.budget_snapshot,
            },
        )
        return ProposalOutcome(
            status="awaiting_approval",
            pending_action=record,
            proposal=proposal,
            message=f"Please approve or reject action {action_id}: {summary}",
        )

    async def handle_paused_chat_turn(
        self,
        *,
        message: str,
        trusted_context: TrustedContext,
    ) -> PausedTurnOutcome | None:
        """Handles incoming /chat turns deterministically when the session has an active pause."""
        pa = await self._repo.get_active_pending_action_for_session(trusted_context.session_id)
        if pa is None:
            return None

        if pa.guest_id != trusted_context.guest_id:
            await self._audit.emit(
                "SECURITY_CROSS_SESSION_DENIED",
                context=trusted_context,
                details={"action_id": pa.action_id, "owner_guest_id": pa.guest_id},
            )
            raise ApprovalError(
                403,
                "CROSS_SESSION_ACCESS_DENIED",
                "Session belongs to a different authenticated guest.",
            )

        now = self._clock()
        if pa.state == PendingActionState.PENDING_APPROVAL and now > pa.expires_at:
            await self._repo.transition_pending_action(
                pa.action_id,
                to_state=PendingActionState.EXPIRED,
                guest_id=trusted_context.guest_id,
                session_id=trusted_context.session_id,
                now=now,
            )
            await self._sessions.append_event(
                session_id=trusted_context.session_id,
                role="system",
                content=f"Pending action {pa.action_id} expired without approval.",
                metadata={"action_id": pa.action_id, "state": PendingActionState.EXPIRED.value},
            )
            await self._audit.emit(
                "APPROVAL_DECIDED",
                context=trusted_context,
                details={"action_id": pa.action_id, "decision": "expire", "new_state": "EXPIRED"},
            )
            return PausedTurnOutcome(
                unlocked=True,
                status="expired",
                action_id=pa.action_id,
                message=f"Your previous pending action ({pa.action_id}) expired. Continuing with your request.",
            )

        if pa.state == PendingActionState.PENDING_APPROVAL and message.strip().lower() in _CHAT_CANCEL_PHRASES:
            await self._repo.transition_pending_action(
                pa.action_id,
                to_state=PendingActionState.CANCELLED,
                guest_id=trusted_context.guest_id,
                session_id=trusted_context.session_id,
                now=now,
            )
            await self._sessions.append_event(
                session_id=trusted_context.session_id,
                role="system",
                content=f"Pending action {pa.action_id} was cancelled by guest; no changes were made.",
                metadata={"action_id": pa.action_id, "state": PendingActionState.CANCELLED.value},
            )
            await self._audit.emit(
                "APPROVAL_DECIDED",
                context=trusted_context,
                details={"action_id": pa.action_id, "decision": "cancel", "new_state": "CANCELLED"},
            )
            return PausedTurnOutcome(
                unlocked=False,
                status="cancelled",
                action_id=pa.action_id,
                message=f"Action {pa.action_id} has been cancelled. No changes were made.",
            )

        return PausedTurnOutcome(
            unlocked=False,
            status="awaiting_approval",
            action_id=pa.action_id,
            proposal_summary=pa.proposal_summary,
            expires_at=pa.expires_at,
            message=(
                f"Conversation is paused awaiting your decision on action {pa.action_id}: "
                f"{pa.proposal_summary} Please approve or reject via /api/v1/approvals/{pa.action_id}, "
                f"or type 'cancel'."
            ),
        )

    async def get_action_for_guest(self, *, action_id: str, trusted_context: TrustedContext) -> PendingActionRecord:
        pa = await self._repo.get_pending_action(action_id)
        if pa is None:
            raise ApprovalError(404, "ACTION_NOT_FOUND", f"Pending action {action_id!r} was not found.")
        if pa.guest_id != trusted_context.guest_id or pa.session_id != trusted_context.session_id:
            await self._audit.emit(
                "SECURITY_CROSS_SESSION_DENIED",
                context=trusted_context,
                details={"action_id": action_id, "target_session": pa.session_id},
            )
            raise ApprovalError(
                403,
                "CROSS_SESSION_ACCESS_DENIED",
                "You are not authorized to access this approval action.",
            )
        now = self._clock()
        if pa.state == PendingActionState.PENDING_APPROVAL and now > pa.expires_at:
            pa = await self._repo.transition_pending_action(
                action_id,
                to_state=PendingActionState.EXPIRED,
                guest_id=trusted_context.guest_id,
                session_id=trusted_context.session_id,
                now=now,
            )
        return pa

    async def decide_action(
        self,
        *,
        action_id: str,
        decision: Literal["approve", "reject", "cancel"],
        trusted_context: TrustedContext,
    ) -> DecisionOutcome:
        """Atomically validates and processes approve/reject/cancel for a paused PendingAction."""
        lock = await self._lock_for(action_id)
        async with lock:
            pa = await self._repo.get_pending_action(action_id)
            if pa is None:
                raise ApprovalError(404, "ACTION_NOT_FOUND", f"Pending action {action_id!r} was not found.")
            if pa.guest_id != trusted_context.guest_id or pa.session_id != trusted_context.session_id:
                await self._audit.emit(
                    "SECURITY_CROSS_SESSION_DENIED",
                    context=trusted_context,
                    details={"action_id": action_id, "target_session": pa.session_id},
                )
                raise ApprovalError(
                    403,
                    "CROSS_SESSION_ACCESS_DENIED",
                    "You are not authorized to decide this approval action.",
                )

            now = self._clock()
            if decision in ("reject", "cancel"):
                target_state = (
                    PendingActionState.REJECTED if decision == "reject" else PendingActionState.CANCELLED
                )
                updated = await self._transition_or_http_error(
                    action_id=action_id,
                    to_state=target_state,
                    trusted_context=trusted_context,
                    now=now,
                )
                outcome_status: Literal["rejected", "cancelled"] = (
                    "rejected" if decision == "reject" else "cancelled"
                )
                msg = (
                    f"Guest rejected action {action_id}; no changes were made."
                    if decision == "reject"
                    else f"Guest cancelled action {action_id}; no changes were made."
                )
                await self._sessions.append_event(
                    session_id=trusted_context.session_id,
                    role="system",
                    content=msg,
                    metadata={"action_id": action_id, "state": updated.state.value},
                )
                await self._audit.emit(
                    "APPROVAL_DECIDED",
                    context=trusted_context,
                    details={"action_id": action_id, "decision": decision, "new_state": updated.state.value},
                )
                return DecisionOutcome(
                    status=outcome_status,
                    action_id=action_id,
                    message=msg,
                    pending_action=updated,
                )

            # Decision == "approve": validate state & expiry first, consume budget, then atomically claim EXECUTING.
            if pa.state != PendingActionState.PENDING_APPROVAL:
                raise ApprovalError(
                    409,
                    "ACTION_ALREADY_DECIDED",
                    f"Action {action_id} is already in state {pa.state.value} and cannot be approved again.",
                )
            if now > pa.expires_at:
                await self._transition_or_http_error(
                    action_id=action_id,
                    to_state=PendingActionState.EXPIRED,
                    trusted_context=trusted_context,
                    now=now,
                )
                await self._audit.emit(
                    "APPROVAL_DECIDED",
                    context=trusted_context,
                    details={"action_id": action_id, "decision": "expire", "new_state": "EXPIRED"},
                )
                raise ApprovalError(410, "ACTION_EXPIRED", f"Pending action {action_id} has expired.")

            exec_budget = ApprovalExecutionBudget(
                config=self._settings.budgets,
                initial_execution_attempts=pa.execution_attempts,
                audit_logger=self._audit,
                context=trusted_context,
            )
            await exec_budget.consume_execute_attempt(action_id)
            grant_id = f"grant_{uuid.uuid4().hex[:16]}"
            executing = await self._claim_or_http_error(
                action_id=action_id,
                trusted_context=trusted_context,
                grant_id=grant_id,
                max_execution_attempts=self._settings.budgets.max_execution_attempts_per_action,
                now=now,
            )
            await self._audit.emit(
                "APPROVAL_DECIDED",
                context=trusted_context,
                details={
                    "action_id": action_id,
                    "decision": "approve",
                    "grant_id": grant_id,
                    "new_state": executing.state.value,
                },
            )

            grant_token = mint_approval_grant_token(
                payload=ApprovalGrantPayload(
                    iss=GRANT_ISSUER,
                    aud=GRANT_AUDIENCE,
                    host_id=self._settings.configured_host_id,
                    grant_id=grant_id,
                    action_id=executing.action_id,
                    idempotency_key=executing.idempotency_key,
                    guest_id=executing.guest_id,
                    room_number=executing.room_number,
                    tool_name=executing.tool_name,
                    payload_hash=executing.payload_hash,
                    expires_at=self._epoch_clock() + 300.0,
                ),
                secret=self._settings.approval_grant_secret,
            )

            exec_headers = {
                **trusted_context.to_mcp_headers(execution_phase="execute"),
                "X-Approval-Grant-Id": grant_id,
                "X-Approval-Grant-Token": grant_token,
                "X-Idempotency-Key": executing.idempotency_key,
                "X-Pending-Action-Id": executing.action_id,
            }
            specialist_name: SpecialistName = TOOL_OWNER_SPECIALIST[executing.tool_name]
            client = self._specialist_client(specialist_name)
            try:
                await self._audit.emit(
                    "MCP_TOOL_CALLED",
                    context=trusted_context,
                    details={
                        "agent_name": specialist_name,
                        "tool_name": executing.tool_name,
                        "execution_phase": "execute",
                        "action_id": executing.action_id,
                        "grant_id": grant_id,
                    },
                )
                async with client.connect(context_headers=exec_headers) as session:
                    exec_res = await session.call_tool(executing.tool_name, executing.tool_arguments)
            except Exception as exc:
                logger.exception("MCP execution error for action %s", action_id, exc_info=exc)
                recovered = await self._finalize_execution_failure(
                    action_id=action_id,
                    trusted_context=trusted_context,
                    error_code="MCP_EXECUTION_ERROR",
                    error_message=_SAFE_EXECUTION_ERROR_MSG,
                    exception_type=type(exc).__name__,
                    now=self._clock(),
                )
                if recovered.state == PendingActionState.COMPLETED:
                    return DecisionOutcome(
                        status="completed",
                        action_id=action_id,
                        message=f"Action {action_id} completed successfully: {recovered.proposal_summary}",
                        pending_action=recovered,
                        execution_result=recovered.execution_result,
                        idempotent_replay=True,
                    )
                return DecisionOutcome(
                    status="failed",
                    action_id=action_id,
                    error_code="MCP_EXECUTION_ERROR",
                    message=_SAFE_EXECUTION_ERROR_MSG,
                    pending_action=recovered,
                )

            await self._audit.emit(
                "MCP_TOOL_RESULT",
                context=trusted_context,
                details={
                    "agent_name": specialist_name,
                    "tool_name": executing.tool_name,
                    "execution_phase": "execute",
                    "status": exec_res.get("status"),
                    "error_code": exec_res.get("error_code"),
                    "idempotent_replay": exec_res.get("idempotent_replay", False),
                },
            )

            if exec_res.get("status") == "executed":
                completed_pa = await self._repo.get_pending_action(action_id)
                assert completed_pa is not None
                replay = bool(exec_res.get("idempotent_replay", False))
                msg = f"Action {action_id} completed successfully: {executing.proposal_summary}"
                await self._sessions.append_event(
                    session_id=trusted_context.session_id,
                    role="system",
                    content=msg,
                    metadata={
                        "action_id": action_id,
                        "state": completed_pa.state.value,
                        "execution_result": exec_res,
                    },
                )
                await self._audit.emit(
                    "IDEMPOTENT_REPLAY_SERVED" if replay else "APPROVAL_EXECUTED",
                    context=trusted_context,
                    details={
                        "action_id": action_id,
                        "tool_name": executing.tool_name,
                        "idempotency_key": executing.idempotency_key,
                    },
                )
                return DecisionOutcome(
                    status="completed",
                    action_id=action_id,
                    message=msg,
                    pending_action=completed_pa,
                    execution_result=exec_res,
                    idempotent_replay=replay,
                )

            err_code = str(exec_res.get("error_code") or "EXECUTION_FAILED")
            err_msg = str(exec_res.get("message") or "Approved action could not be completed.")
            recovered_or_failed = await self._finalize_execution_failure(
                action_id=action_id,
                trusted_context=trusted_context,
                error_code=err_code,
                error_message=err_msg,
                now=self._clock(),
            )
            if recovered_or_failed.state == PendingActionState.COMPLETED:
                return DecisionOutcome(
                    status="completed",
                    action_id=action_id,
                    message=f"Action {action_id} completed successfully: {recovered_or_failed.proposal_summary}",
                    pending_action=recovered_or_failed,
                    execution_result=recovered_or_failed.execution_result,
                    idempotent_replay=True,
                )
            return DecisionOutcome(
                status="failed",
                action_id=action_id,
                error_code=err_code,
                message=err_msg,
                pending_action=recovered_or_failed,
                execution_result=exec_res,
            )

    async def _claim_or_http_error(
        self,
        *,
        action_id: str,
        trusted_context: TrustedContext,
        grant_id: str,
        max_execution_attempts: int,
        now: datetime,
    ) -> PendingActionRecord:
        try:
            return await self._repo.claim_approval_for_execution(
                action_id,
                guest_id=trusted_context.guest_id,
                session_id=trusted_context.session_id,
                grant_id=grant_id,
                max_execution_attempts=max_execution_attempts,
                now=now,
            )
        except DomainError as exc:
            await self._raise_mapped_approval_error(action_id=action_id, exc=exc, trusted_context=trusted_context)

    async def _raise_mapped_approval_error(
        self,
        *,
        action_id: str,
        exc: DomainError,
        trusted_context: TrustedContext,
    ) -> Any:
        if exc.error_code == "ACTION_EXPIRED":
            await self._audit.emit(
                "APPROVAL_DECIDED",
                context=trusted_context,
                details={"action_id": action_id, "decision": "expire", "new_state": "EXPIRED"},
            )
            raise ApprovalError(410, "ACTION_EXPIRED", exc.message) from exc
        if exc.error_code == "INVALID_STATE_TRANSITION":
            raise ApprovalError(409, "ACTION_ALREADY_DECIDED", exc.message) from exc
        if exc.error_code == "UNAUTHORIZED_APPROVAL_GUEST":
            raise ApprovalError(403, "CROSS_SESSION_ACCESS_DENIED", exc.message) from exc
        if exc.error_code == "PENDING_ACTION_NOT_FOUND":
            raise ApprovalError(404, "ACTION_NOT_FOUND", exc.message) from exc
        if exc.error_code == "EXECUTION_BUDGET_EXCEEDED":
            raise ApprovalError(409, "ACTION_ALREADY_DECIDED", exc.message) from exc
        raise ApprovalError(400, exc.error_code, exc.message) from exc

    async def _transition_or_http_error(
        self,
        *,
        action_id: str,
        to_state: PendingActionState,
        trusted_context: TrustedContext,
        grant_id: str | None = None,
        now: datetime,
    ) -> PendingActionRecord:
        try:
            return await self._repo.transition_pending_action(
                action_id,
                to_state=to_state,
                guest_id=trusted_context.guest_id,
                session_id=trusted_context.session_id,
                grant_id=grant_id,
                now=now,
            )
        except DomainError as exc:
            await self._raise_mapped_approval_error(action_id=action_id, exc=exc, trusted_context=trusted_context)

    async def _finalize_execution_failure(
        self,
        *,
        action_id: str,
        trusted_context: TrustedContext,
        error_code: str,
        error_message: str,
        now: datetime,
        exception_type: str | None = None,
    ) -> PendingActionRecord:
        # Reconcile first in case an upstream commit actually succeeded before a transport error.
        await self._repo.reconcile_stale_executing_actions()
        current = await self._repo.get_pending_action(action_id)
        if current is not None and current.state == PendingActionState.COMPLETED:
            msg = f"Action {action_id} completed successfully: {current.proposal_summary}"
            await self._sessions.append_event(
                session_id=trusted_context.session_id,
                role="system",
                content=msg,
                metadata={
                    "action_id": action_id,
                    "state": PendingActionState.COMPLETED.value,
                    "execution_result": current.execution_result,
                },
            )
            await self._audit.emit(
                "IDEMPOTENT_REPLAY_SERVED",
                context=trusted_context,
                details={
                    "action_id": action_id,
                    "tool_name": current.tool_name,
                    "idempotency_key": current.idempotency_key,
                    "recovered_from_transport_error": True,
                },
            )
            return current

        if current is not None and current.state in (PendingActionState.APPROVED, PendingActionState.EXECUTING):
            current = await self._repo.transition_pending_action(
                action_id,
                to_state=PendingActionState.FAILED,
                guest_id=trusted_context.guest_id,
                session_id=trusted_context.session_id,
                now=now,
            )
        await self._sessions.append_event(
            session_id=trusted_context.session_id,
            role="system",
            content=f"Action {action_id} failed ({error_code}): {error_message}",
            metadata={"action_id": action_id, "error_code": error_code},
        )
        audit_details: dict[str, Any] = {
            "action_id": action_id,
            "error_code": error_code,
            "message": error_message,
        }
        if exception_type is not None:
            audit_details["exception_type"] = exception_type
        await self._audit.emit(
            "APPROVAL_EXECUTION_FAILED",
            context=trusted_context,
            details=audit_details,
        )
        assert current is not None
        return current

    async def reconcile_on_startup(self) -> list[PendingActionRecord]:
        """Reconciles stale EXECUTING actions on startup cleanly against IdempotencyExecutionLog."""
        reconciled = await self._repo.reconcile_stale_executing_actions()
        for record in reconciled:
            await self._audit.emit(
                "STARTUP_ACTION_RECONCILED",
                details={
                    "action_id": record.action_id,
                    "session_id": record.session_id,
                    "state": record.state.value,
                    "grant_consumed": record.grant_consumed,
                },
            )
        return reconciled
