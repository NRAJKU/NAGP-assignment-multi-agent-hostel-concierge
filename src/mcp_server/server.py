"""Sunrise Hostel Concierge MCP Server exposing exactly four business tools over Streamable HTTP."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
import contextlib
from datetime import date, datetime
import logging
import os
from pathlib import Path
import re
import time
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import ConfigDict, Field
from starlette.applications import Starlette
import uvicorn

from src.domain.booking_service import BookingService
from src.domain.kitchen_service import KitchenService
from src.domain.models import (
    BookingActionType,
    DomainError,
    MealCategory,
    OrderLineInput,
    compute_payload_hash,
)
from src.domain.repository import SQLiteConciergeRepository
from src.mcp_server.security import (
    GRANT_AUDIENCE,
    GRANT_ISSUER,
    SPECIALIST_TOOL_ALLOWLISTS,
    HostHmacAuthMiddleware,
    McpSecurityConfig,
    NonceReplayCache,
    SQLiteNonceReplayCache,
    VerifiedMcpRequestContext,
    server_verified_context,
    verify_approval_grant_token,
)

logger = logging.getLogger(__name__)
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _error_envelope(error_code: str, message: str) -> dict[str, str]:
    return {
        "status": "error",
        "error_code": error_code,
        "message": message,
    }


def _unexpected_tool_error(tool_name: str, exc: Exception) -> dict[str, str]:
    logger.exception("Unhandled internal error inside MCP tool %s", tool_name, exc_info=exc)
    return _error_envelope(
        "INTERNAL_SERVER_ERROR",
        "An unexpected internal error occurred while processing the request.",
    )


def _require_verified_context(tool_name: str) -> VerifiedMcpRequestContext:
    ctx = server_verified_context.get()
    if ctx is None or not ctx.guest_id or not ctx.room_number:
        raise DomainError(
            "TRUSTED_CONTEXT_MISSING",
            "Authenticated trusted guest and room context headers are required.",
        )
    allowed = SPECIALIST_TOOL_ALLOWLISTS.get(ctx.specialist_id)  # type: ignore[arg-type]
    if allowed is None or tool_name not in allowed:
        raise DomainError(
            "TOOL_NOT_ALLOWED",
            f"Authenticated specialist {ctx.specialist_id or '<missing>'!r} is not allowed to invoke {tool_name!r}.",
        )
    return ctx


def _lock_tool_schema_extra_forbid(mcp_server: MCPServer, tool_name: str) -> None:
    tool = mcp_server._tool_manager.get_tool(tool_name)
    assert tool is not None, f"Expected tool {tool_name!r} to be registered"
    tool.fn_metadata.arg_model.model_config = ConfigDict(extra="forbid")
    tool.fn_metadata.arg_model.model_rebuild(force=True)
    tool.parameters = tool.fn_metadata.arg_model.model_json_schema(by_alias=True)


def build_mcp_server(
    *,
    repository: SQLiteConciergeRepository,
    security_config: McpSecurityConfig,
    clock: Callable[[], datetime] | None = None,
    epoch_clock: Callable[[], float] = time.time,
    manage_repository_lifespan: bool = True,
) -> MCPServer:
    """Builds the official MCPServer exposing only the four Sunrise Hostel tools."""
    booking_service = BookingService(repository)
    kitchen_service = KitchenService(repository)

    @contextlib.asynccontextmanager
    async def mcp_lifespan(_server: MCPServer) -> AsyncIterator[None]:
        if manage_repository_lifespan:
            await repository.initialize()
        try:
            yield
        finally:
            if manage_repository_lifespan:
                await repository.close()

    mcp_server = MCPServer(
        name="sunrise-hostel-concierge",
        title="Sunrise Hostel Concierge MCP Server",
        instructions="Exposes exactly four booking and kitchen tools backed by trusted context.",
        lifespan=mcp_lifespan,
    )

    @mcp_server.tool()
    async def get_my_booking() -> dict[str, Any]:
        """Retrieves the logged-in guest's own booking details using trusted guest context."""
        try:
            ctx = _require_verified_context("get_my_booking")
            booking = await booking_service.get_my_booking(
                guest_id=ctx.guest_id,
                room_number=ctx.room_number,
            )
            return {
                "status": "ok",
                "booking": booking.to_tool_booking_dict(),
            }
        except DomainError as exc:
            return exc.to_dict()
        except Exception as exc:
            return _unexpected_tool_error("get_my_booking", exc)

    @mcp_server.tool()
    async def request_booking_action(
        action: Annotated[
            BookingActionType,
            Field(description="Explicit booking action: 'check_in' or 'check_out'. Must never be guessed."),
        ],
        requested_time: Annotated[
            str | None,
            Field(
                default=None,
                description="Optional requested local time in zero-padded 24-hour HH:MM format, e.g. '07:00'.",
            ),
        ] = None,
        target_date: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Optional target ISO date in YYYY-MM-DD format, e.g. '2026-12-08'. "
                    "Never pass relative words like 'tomorrow'."
                ),
            ),
        ] = None,
        notes: Annotated[
            str | None,
            Field(
                default=None,
                max_length=200,
                description="Optional brief note such as early checkout request.",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Validates or executes (with approval grant) check-in or check-out for the trusted guest."""
        try:
            ctx = _require_verified_context("request_booking_action")
            if requested_time is not None and not _HHMM_RE.match(requested_time):
                raise DomainError(
                    "INVALID_BOOKING_ACTION",
                    f"requested_time must be HH:MM (24h), got {requested_time!r}.",
                )
            parsed_date: date | None = None
            if target_date is not None:
                try:
                    parsed_date = date.fromisoformat(target_date)
                except ValueError as exc:
                    raise DomainError(
                        "INVALID_BOOKING_ACTION",
                        f"target_date must be YYYY-MM-DD, got {target_date!r}.",
                    ) from exc

            phase = ctx.execution_phase
            if phase == "validate":
                proposal = await booking_service.validate_booking_action(
                    guest_id=ctx.guest_id,
                    room_number=ctx.room_number,
                    action=action,
                    requested_time=requested_time,
                    target_date=parsed_date,
                    notes=notes,
                )
                return {
                    "status": "proposal_ready",
                    "phase": "validate",
                    "proposal": proposal.model_dump(mode="json"),
                }

            if phase == "execute":
                if (
                    not ctx.approval_grant_id
                    or not ctx.approval_grant_token
                    or not ctx.idempotency_key
                    or not ctx.action_id
                ):
                    return _error_envelope(
                        "APPROVAL_GRANT_REQUIRED",
                        "Execution phase requires a valid approval grant, action ID, and idempotency key.",
                    )

                canonical_args = {
                    "action": action,
                    "requested_time": requested_time,
                    "target_date": parsed_date.isoformat() if parsed_date else None,
                    "notes": notes,
                }
                payload_hash = compute_payload_hash(canonical_args)
                try:
                    verify_approval_grant_token(
                        token=ctx.approval_grant_token,
                        secret=security_config.approval_grant_secret,
                        expected_grant_id=ctx.approval_grant_id,
                        expected_action_id=ctx.action_id,
                        expected_idempotency_key=ctx.idempotency_key,
                        expected_guest_id=ctx.guest_id,
                        expected_room_number=ctx.room_number,
                        expected_tool_name="request_booking_action",
                        expected_payload_hash=payload_hash,
                        expected_host_id=ctx.host_id,
                        expected_iss=GRANT_ISSUER,
                        expected_aud=GRANT_AUDIENCE,
                        now_epoch=epoch_clock(),
                    )
                except ValueError as exc:
                    return _error_envelope("APPROVAL_GRANT_INVALID", str(exc))

                now_dt = clock() if clock is not None else None
                result, replay = await booking_service.execute_booking_action(
                    action_id=ctx.action_id,
                    idempotency_key=ctx.idempotency_key,
                    guest_id=ctx.guest_id,
                    room_number=ctx.room_number,
                    action=action,
                    requested_time=requested_time,
                    target_date=parsed_date,
                    notes=notes,
                    grant_id=ctx.approval_grant_id,
                    now=now_dt,
                )
                return {
                    "status": "executed",
                    "phase": "execute",
                    "idempotent_replay": replay,
                    **result.model_dump(mode="json"),
                }

            return _error_envelope(
                "APPROVAL_GRANT_REQUIRED",
                f"Execution phase must be 'validate' or 'execute' (got {phase!r}).",
            )
        except DomainError as exc:
            return exc.to_dict()
        except Exception as exc:
            return _unexpected_tool_error("request_booking_action", exc)

    @mcp_server.tool()
    async def get_menu_and_status(
        query: Annotated[
            str | None,
            Field(
                default=None,
                max_length=100,
                description="Optional case-insensitive menu item substring filter (e.g. 'coffee'), or null for all items.",
            ),
        ] = None,
        meal_category: Annotated[
            MealCategory | None,
            Field(
                default=None,
                description="Optional meal filter: 'breakfast', 'lunch', 'dinner', or 'all_day'.",
            ),
        ] = None,
        check_time: Annotated[
            str | None,
            Field(
                default=None,
                description="Optional hypothetical 24-hour HH:MM time to check meal availability, e.g. '07:00'.",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Returns kitchen hours, current open/closed status, and menu items with stock and allergens."""
        try:
            _require_verified_context("get_menu_and_status")
            if check_time is not None and not _HHMM_RE.match(check_time):
                raise DomainError(
                    "INVALID_TIME_FORMAT",
                    f"check_time must be HH:MM (24h), got {check_time!r}.",
                )
            now_dt = clock() if clock is not None else None
            res = await kitchen_service.get_menu_and_status(
                query=query,
                meal_category=meal_category,
                check_time=check_time,
                now=now_dt,
            )
            return {
                "status": "ok",
                **res.model_dump(mode="json"),
            }
        except DomainError as exc:
            return exc.to_dict()
        except Exception as exc:
            return _unexpected_tool_error("get_menu_and_status", exc)

    @mcp_server.tool()
    async def place_kitchen_order(
        items: Annotated[
            list[OrderLineInput],
            Field(
                min_length=1,
                max_length=20,
                description="Non-empty list of ordered menu lines with item_id_or_name and integer quantity >= 1.",
            ),
        ],
        special_instructions: Annotated[
            str | None,
            Field(
                default=None,
                max_length=200,
                description="Optional preparation or delivery note (up to 200 characters).",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Validates or executes (with approval grant) a kitchen order to the trusted guest's room."""
        try:
            ctx = _require_verified_context("place_kitchen_order")
            now_dt = clock() if clock is not None else None
            phase = ctx.execution_phase

            if phase == "validate":
                proposal = await kitchen_service.validate_kitchen_order(
                    guest_id=ctx.guest_id,
                    room_number=ctx.room_number,
                    items=items,
                    special_instructions=special_instructions,
                    now=now_dt,
                )
                return {
                    "status": "proposal_ready",
                    "phase": "validate",
                    "proposal": proposal.model_dump(mode="json"),
                }

            if phase == "execute":
                if (
                    not ctx.approval_grant_id
                    or not ctx.approval_grant_token
                    or not ctx.idempotency_key
                    or not ctx.action_id
                ):
                    return _error_envelope(
                        "APPROVAL_GRANT_REQUIRED",
                        "Execution phase requires a valid approval grant, action ID, and idempotency key.",
                    )

                canonical_args = {
                    "items": [
                        {"item_id_or_name": ln.item_id_or_name, "quantity": ln.quantity}
                        for ln in items
                    ],
                    "special_instructions": special_instructions,
                }
                payload_hash = compute_payload_hash(canonical_args)
                try:
                    verify_approval_grant_token(
                        token=ctx.approval_grant_token,
                        secret=security_config.approval_grant_secret,
                        expected_grant_id=ctx.approval_grant_id,
                        expected_action_id=ctx.action_id,
                        expected_idempotency_key=ctx.idempotency_key,
                        expected_guest_id=ctx.guest_id,
                        expected_room_number=ctx.room_number,
                        expected_tool_name="place_kitchen_order",
                        expected_payload_hash=payload_hash,
                        expected_host_id=ctx.host_id,
                        expected_iss=GRANT_ISSUER,
                        expected_aud=GRANT_AUDIENCE,
                        now_epoch=epoch_clock(),
                    )
                except ValueError as exc:
                    return _error_envelope("APPROVAL_GRANT_INVALID", str(exc))

                result, replay = await kitchen_service.execute_kitchen_order(
                    action_id=ctx.action_id,
                    idempotency_key=ctx.idempotency_key,
                    guest_id=ctx.guest_id,
                    room_number=ctx.room_number,
                    items=items,
                    special_instructions=special_instructions,
                    grant_id=ctx.approval_grant_id,
                    now=now_dt,
                )
                return {
                    "status": "executed",
                    "phase": "execute",
                    "idempotent_replay": replay,
                    **result.model_dump(mode="json"),
                }

            return _error_envelope(
                "APPROVAL_GRANT_REQUIRED",
                f"Execution phase must be 'validate' or 'execute' (got {phase!r}).",
            )
        except DomainError as exc:
            return exc.to_dict()
        except Exception as exc:
            return _unexpected_tool_error("place_kitchen_order", exc)

    for name in (
        "get_my_booking",
        "request_booking_action",
        "get_menu_and_status",
        "place_kitchen_order",
    ):
        _lock_tool_schema_extra_forbid(mcp_server, name)

    return mcp_server


def create_mcp_asgi_app(
    *,
    repository: SQLiteConciergeRepository,
    security_config: McpSecurityConfig,
    replay_cache: NonceReplayCache | SQLiteNonceReplayCache | None = None,
    mcp_path: str = "/mcp",
    clock: Callable[[], datetime] | None = None,
    epoch_clock: Callable[[], float] = time.time,
    manage_repository_lifespan: bool = True,
) -> tuple[MCPServer, Starlette, NonceReplayCache | SQLiteNonceReplayCache]:
    """Builds the Streamable HTTP Starlette app wrapped with HostHmacAuthMiddleware."""
    cache: NonceReplayCache | SQLiteNonceReplayCache = replay_cache or SQLiteNonceReplayCache(
        repository=repository,
        clock=epoch_clock,
        max_skew_seconds=security_config.max_clock_skew_seconds,
        safety_margin_seconds=security_config.nonce_safety_margin_seconds,
        ttl_seconds=security_config.nonce_ttl_seconds,
    )
    mcp_server = build_mcp_server(
        repository=repository,
        security_config=security_config,
        clock=clock,
        epoch_clock=epoch_clock,
        manage_repository_lifespan=manage_repository_lifespan,
    )
    starlette_app = mcp_server.streamable_http_app(
        streamable_http_path=mcp_path,
        stateless_http=True,
    )
    starlette_app.add_middleware(
        HostHmacAuthMiddleware,
        config=security_config,
        replay_cache=cache,
        mcp_path=mcp_path,
        clock=epoch_clock,
    )
    return mcp_server, starlette_app, cache


def main() -> None:
    """Standalone Streamable HTTP MCP server entry point."""
    root_dir = Path(__file__).resolve().parents[2]
    db_path = Path(os.environ.get("CONCIERGE_DB_PATH", root_dir / "runtime" / "concierge.db"))
    data_dir = Path(os.environ.get("CONCIERGE_DATA_DIR", root_dir / "data"))
    host_secret = os.environ["MCP_HOST_SHARED_SECRET"]
    booking_secret = os.environ["MCP_BOOKING_SPECIALIST_SECRET"]
    kitchen_secret = os.environ["MCP_KITCHEN_SPECIALIST_SECRET"]
    grant_secret = os.environ["MCP_APPROVAL_GRANT_SECRET"]
    host = os.environ.get("MCP_SERVER_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_SERVER_PORT", "8001"))

    security_config = McpSecurityConfig(
        host_shared_secret=host_secret,
        booking_specialist_secret=booking_secret,
        kitchen_specialist_secret=kitchen_secret,
        approval_grant_secret=grant_secret,
    )
    repository = SQLiteConciergeRepository(db_path=db_path, data_dir=data_dir)
    _mcp_server, asgi_app, _cache = create_mcp_asgi_app(
        repository=repository,
        security_config=security_config,
    )
    uvicorn.run(asgi_app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
