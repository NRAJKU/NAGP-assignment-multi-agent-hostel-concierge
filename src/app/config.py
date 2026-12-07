"""Externalized application, budget, approval, and MCP configuration."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from src.mcp_server.security import (
    CONFIGURED_HOST_ID,
    MAX_CLOCK_SKEW_SECONDS,
    NONCE_SAFETY_MARGIN_SECONDS,
    McpSecurityConfig,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL_NAME = "gemini-3.5-flash-lite"
APPROVAL_GATED_TOOLS_DEFAULT: frozenset[str] = frozenset({
    "request_booking_action",
    "place_kitchen_order",
})


class BudgetConfig(BaseModel):
    """Per-request model, specialist, tool, and approval-resume budget limits."""

    model_config = ConfigDict(extra="forbid")

    max_model_calls_orchestrator: int = Field(default=6, ge=1)
    max_model_calls_booking: int = Field(default=4, ge=1)
    max_model_calls_kitchen: int = Field(default=4, ge=1)
    max_specialist_calls_total: int = Field(default=4, ge=1)
    max_calls_per_specialist: int = Field(default=2, ge=1)
    max_tool_calls_orchestrator: int = Field(default=4, ge=1)
    max_calls_get_my_booking: int = Field(default=3, ge=1)
    max_calls_request_booking_action: int = Field(default=2, ge=1)
    max_calls_get_menu_and_status: int = Field(default=3, ge=1)
    max_calls_place_kitchen_order: int = Field(default=2, ge=1)
    max_execution_attempts_per_action: int = Field(default=1, ge=1)
    max_approval_resume_model_calls: int = Field(default=1, ge=0)

    def model_limit_for(self, agent_name: str) -> int:
        mapping = {
            "orchestrator": self.max_model_calls_orchestrator,
            "booking_specialist": self.max_model_calls_booking,
            "kitchen_specialist": self.max_model_calls_kitchen,
        }
        if agent_name not in mapping:
            raise ValueError(f"Unknown agent {agent_name!r}")
        return mapping[agent_name]

    def tool_limit_for(self, tool_name: str) -> int:
        mapping = {
            "get_my_booking": self.max_calls_get_my_booking,
            "request_booking_action": self.max_calls_request_booking_action,
            "get_menu_and_status": self.max_calls_get_menu_and_status,
            "place_kitchen_order": self.max_calls_place_kitchen_order,
        }
        if tool_name not in mapping:
            raise ValueError(f"Unknown MCP tool {tool_name!r}")
        return mapping[tool_name]


class AppSettings(BaseModel):
    """Typed trusted-application settings configured from environment or test overrides."""

    model_config = ConfigDict(extra="forbid")

    db_path: Path = Field(default=PROJECT_ROOT / "runtime" / "concierge.db")
    data_dir: Path = Field(default=PROJECT_ROOT / "data")
    audit_log_path: Path | None = Field(default=PROJECT_ROOT / "logs" / "audit.jsonl")

    default_guest_id: str = Field(default="G003", min_length=1)
    default_room_number: str = Field(default="305", min_length=1)

    mcp_url: str = Field(default="http://127.0.0.1:8001/mcp", min_length=1)
    configured_host_id: str = Field(default=CONFIGURED_HOST_ID, min_length=1)
    host_shared_secret: str = Field(min_length=16)
    booking_specialist_secret: str = Field(min_length=16)
    kitchen_specialist_secret: str = Field(min_length=16)
    approval_grant_secret: str = Field(min_length=16)
    max_clock_skew_seconds: int = Field(default=MAX_CLOCK_SKEW_SECONDS, ge=1)
    nonce_safety_margin_seconds: int = Field(default=NONCE_SAFETY_MARGIN_SECONDS, ge=0)

    approval_ttl_seconds: int = Field(default=900, ge=1)
    approval_gated_tools: frozenset[str] = Field(default=APPROVAL_GATED_TOOLS_DEFAULT)
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)
    model_name: str = Field(default=DEFAULT_MODEL_NAME, min_length=1)
    hotel_timezone: str = Field(default="Asia/Kolkata", min_length=1)
    max_history_turns: int = Field(default=20, ge=1)

    def to_mcp_security_config(self) -> McpSecurityConfig:
        return McpSecurityConfig(
            configured_host_id=self.configured_host_id,
            host_shared_secret=self.host_shared_secret,
            booking_specialist_secret=self.booking_specialist_secret,
            kitchen_specialist_secret=self.kitchen_specialist_secret,
            approval_grant_secret=self.approval_grant_secret,
            max_clock_skew_seconds=self.max_clock_skew_seconds,
            nonce_safety_margin_seconds=self.nonce_safety_margin_seconds,
            nonce_ttl_seconds=2 * self.max_clock_skew_seconds + self.nonce_safety_margin_seconds,
        )

    def secret_for_specialist(self, specialist_name: str) -> str:
        if specialist_name == "booking_specialist":
            return self.booking_specialist_secret
        if specialist_name == "kitchen_specialist":
            return self.kitchen_specialist_secret
        raise ValueError(f"Unknown specialist {specialist_name!r}")

    @classmethod
    def from_env(cls) -> AppSettings:
        budgets = BudgetConfig(
            max_model_calls_orchestrator=int(os.environ.get("MAX_MODEL_CALLS_ORCHESTRATOR", "6")),
            max_model_calls_booking=int(os.environ.get("MAX_MODEL_CALLS_BOOKING", "4")),
            max_model_calls_kitchen=int(os.environ.get("MAX_MODEL_CALLS_KITCHEN", "4")),
            max_specialist_calls_total=int(os.environ.get("MAX_SPECIALIST_CALLS_TOTAL", "4")),
            max_calls_per_specialist=int(os.environ.get("MAX_CALLS_PER_SPECIALIST", "2")),
            max_tool_calls_orchestrator=int(os.environ.get("MAX_TOOL_CALLS_ORCHESTRATOR", "4")),
            max_calls_get_my_booking=int(os.environ.get("MAX_CALLS_GET_MY_BOOKING", "3")),
            max_calls_request_booking_action=int(os.environ.get("MAX_CALLS_REQUEST_BOOKING_ACTION", "2")),
            max_calls_get_menu_and_status=int(os.environ.get("MAX_CALLS_GET_MENU_AND_STATUS", "3")),
            max_calls_place_kitchen_order=int(os.environ.get("MAX_CALLS_PLACE_KITCHEN_ORDER", "2")),
            max_execution_attempts_per_action=int(os.environ.get("MAX_EXECUTION_ATTEMPTS_PER_ACTION", "1")),
            max_approval_resume_model_calls=int(os.environ.get("MAX_APPROVAL_RESUME_MODEL_CALLS", "1")),
        )
        audit_raw = os.environ.get("CONCIERGE_AUDIT_LOG_PATH", str(PROJECT_ROOT / "logs" / "audit.jsonl"))
        return cls(
            db_path=Path(os.environ.get("CONCIERGE_DB_PATH", PROJECT_ROOT / "runtime" / "concierge.db")),
            data_dir=Path(os.environ.get("CONCIERGE_DATA_DIR", PROJECT_ROOT / "data")),
            audit_log_path=Path(audit_raw) if audit_raw else None,
            default_guest_id=os.environ.get("CONCIERGE_DEFAULT_GUEST_ID", "G003"),
            default_room_number=os.environ.get("CONCIERGE_DEFAULT_ROOM_NUMBER", "305"),
            mcp_url=os.environ.get("CONCIERGE_MCP_URL", "http://127.0.0.1:8001/mcp"),
            host_shared_secret=os.environ["MCP_HOST_SHARED_SECRET"],
            booking_specialist_secret=os.environ["MCP_BOOKING_SPECIALIST_SECRET"],
            kitchen_specialist_secret=os.environ["MCP_KITCHEN_SPECIALIST_SECRET"],
            approval_grant_secret=os.environ["MCP_APPROVAL_GRANT_SECRET"],
            approval_ttl_seconds=int(os.environ.get("APPROVAL_TTL_SECONDS", "900")),
            budgets=budgets,
            model_name=os.environ.get("CONCIERGE_MODEL", DEFAULT_MODEL_NAME).strip() or DEFAULT_MODEL_NAME,
            hotel_timezone=os.environ.get("CONCIERGE_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata",
            max_history_turns=int(os.environ.get("CONCIERGE_MAX_HISTORY_TURNS", "20")),
        )
