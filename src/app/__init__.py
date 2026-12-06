"""Sunrise Hostel Concierge Trusted Application Layer package."""

from src.app.approval_manager import (
    TOOL_OWNER_SPECIALIST,
    ApprovalError,
    ApprovalManager,
    DecisionOutcome,
    PausedTurnOutcome,
    ProposalOutcome,
)
from src.app.audit import AuditEvent, AuditLogger
from src.app.config import APPROVAL_GATED_TOOLS_DEFAULT, AppSettings, BudgetConfig
from src.app.context import (
    RequestState,
    SessionAccessError,
    SessionRecord,
    TrustedContext,
    TrustedSessionStore,
    active_request_state,
    active_trusted_context,
    bind_request_state,
    bind_trusted_context,
    require_trusted_context,
)
from src.app.guards import (
    AGENT_TOOL_ALLOWLISTS,
    ApprovalExecutionBudget,
    BudgetExceededError,
    BudgetTracker,
    GuardSecurityError,
    RoomIsolationGuard,
    ToolAuthorizationGuard,
)

__all__ = [
    "AGENT_TOOL_ALLOWLISTS",
    "APPROVAL_GATED_TOOLS_DEFAULT",
    "AppSettings",
    "ApprovalError",
    "ApprovalExecutionBudget",
    "ApprovalManager",
    "AuditEvent",
    "AuditLogger",
    "BudgetConfig",
    "BudgetExceededError",
    "BudgetTracker",
    "DecisionOutcome",
    "GuardSecurityError",
    "PausedTurnOutcome",
    "ProposalOutcome",
    "RequestState",
    "RoomIsolationGuard",
    "SessionAccessError",
    "SessionRecord",
    "TOOL_OWNER_SPECIALIST",
    "ToolAuthorizationGuard",
    "TrustedContext",
    "TrustedSessionStore",
    "active_request_state",
    "active_trusted_context",
    "bind_request_state",
    "bind_trusted_context",
    "require_trusted_context",
]
