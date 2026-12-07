"""Phase 3 integration, schema, allow-list, trusted context, grant, and HMAC tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import socket
import time
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import ValidationError
import pytest
import uvicorn

from src.domain.models import PendingActionRecord, PendingActionState, compute_payload_hash
from src.domain.repository import SQLiteConciergeRepository
from src.mcp_server.client import (
    IdentityOverrideError,
    SpecialistMcpClient,
    ToolAllowListError,
    create_signed_mcp_http_client_factory,
    create_specialist_mcp_toolset,
    mcp_client_context_headers,
)
from src.mcp_server.security import (
    CONFIGURED_HOST_ID,
    FORBIDDEN_MODEL_ARG_KEYS,
    GRANT_AUDIENCE,
    GRANT_ISSUER,
    ApprovalGrantPayload,
    McpSecurityConfig,
    NonceReplayCache,
    SQLiteNonceReplayCache,
    build_canonical_signing_string,
    compute_host_signature,
    compute_payload_digest,
    mint_approval_grant_token,
    sign_host_headers,
)
from src.mcp_server.server import create_mcp_asgi_app

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
KOLKATA_TZ = ZoneInfo("Asia/Kolkata")
HOST_SECRET = "phase3-test-host-shared-secret-01"
BOOKING_SECRET = "phase3-test-booking-secret-02"
KITCHEN_SECRET = "phase3-test-kitchen-secret-03"
GRANT_SECRET = "phase3-test-approval-grant-secret-04"


class _MutableClock:
    """Deterministic clock helper for kitchen hours and HMAC replay window tests."""

    def __init__(self, initial_dt: datetime, initial_epoch: float = 1_700_000_000.0) -> None:
        self.dt = initial_dt
        self.epoch = initial_epoch

    def now_dt(self) -> datetime:
        return self.dt

    def now_epoch(self) -> float:
        return self.epoch

    def advance_seconds(self, seconds: float) -> None:
        self.epoch += seconds
        self.dt = self.dt + timedelta(seconds=seconds)


def _reserve_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _parse_mcp_call_result(result: Any) -> dict[str, Any]:
    if result.structured_content is not None:
        return dict(result.structured_content)
    is_error = bool(result.is_error)
    if result.content:
        text = getattr(result.content[0], "text", None)
        if isinstance(text, str):
            try:
                return dict(json.loads(text))
            except json.JSONDecodeError:
                return {"status": "error", "is_error": is_error, "message": text}
    return {"status": "error", "is_error": is_error}


def _mcp_init_payload() -> bytes:
    return json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "phase3-asgi-test", "version": "0.1"},
        },
    }).encode("utf-8")


def _trusted_headers(
    guest_id: str,
    room_number: str,
    *,
    specialist_id: str | None = None,
    request_id: str = "req-test-1",
    execution_phase: str | None = None,
    action_id: str | None = None,
    idempotency_key: str | None = None,
    grant_id: str | None = None,
    grant_token: str | None = None,
) -> dict[str, str]:
    headers = {
        "X-Trusted-Guest-Id": guest_id,
        "X-Trusted-Room-Number": room_number,
        "X-Trusted-Request-Id": request_id,
    }
    if specialist_id is not None:
        headers["X-Trusted-Specialist-Id"] = specialist_id
    if execution_phase is not None:
        headers["X-Execution-Phase"] = execution_phase
    if action_id is not None:
        headers["X-Pending-Action-Id"] = action_id
    if idempotency_key is not None:
        headers["X-Idempotency-Key"] = idempotency_key
    if grant_id is not None:
        headers["X-Approval-Grant-Id"] = grant_id
    if grant_token is not None:
        headers["X-Approval-Grant-Token"] = grant_token
    return headers


@contextlib.asynccontextmanager
async def _running_mcp_server(
    tmp_path: Path,
    *,
    initial_dt: datetime | None = None,
) -> AsyncIterator[tuple[str, SQLiteConciergeRepository, McpSecurityConfig, _MutableClock]]:
    clock = _MutableClock(
        initial_dt or datetime(2026, 12, 7, 8, 30, tzinfo=KOLKATA_TZ),
    )
    repo = SQLiteConciergeRepository(db_path=tmp_path / "concierge.db", data_dir=DATA_DIR)
    sec = McpSecurityConfig(
        configured_host_id=CONFIGURED_HOST_ID,
        host_shared_secret=HOST_SECRET,
        booking_specialist_secret=BOOKING_SECRET,
        kitchen_specialist_secret=KITCHEN_SECRET,
        approval_grant_secret=GRANT_SECRET,
    )
    _, app, _ = create_mcp_asgi_app(
        repository=repo,
        security_config=sec,
        clock=clock.now_dt,
        epoch_clock=time.time,
        manage_repository_lifespan=True,
    )
    port = _reserve_loopback_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="on",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                task.result()
            await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{port}/mcp", repo, sec, clock
    finally:
        server.should_exit = True
        await task


async def _prepare_approved_action(
    repo: SQLiteConciergeRepository,
    *,
    action_id: str,
    idempotency_key: str,
    guest_id: str,
    room_number: str,
    owning_specialist: str,
    tool_name: str,
    canonical_args: dict[str, Any],
    summary: str,
    now_dt: datetime,
    now_epoch: float,
    grant_secret: str = GRANT_SECRET,
    grant_id: str = "grant-1",
    grant_ttl_seconds: float = 300.0,
    grant_guest_override: str | None = None,
    grant_room_override: str | None = None,
    grant_payload_hash_override: str | None = None,
    grant_iss_override: str | None = None,
    grant_aud_override: str | None = None,
    grant_host_override: str | None = None,
    target_state: PendingActionState = PendingActionState.APPROVED,
) -> tuple[str, str]:
    payload_hash = compute_payload_hash(canonical_args)
    pending = PendingActionRecord(
        action_id=action_id,
        idempotency_key=idempotency_key,
        session_id="sess-1",
        request_id="req-1",
        guest_id=guest_id,
        room_number=room_number,
        owning_specialist=owning_specialist,
        tool_name=tool_name,
        tool_arguments=canonical_args,
        proposal_summary=summary,
        proposal_details=canonical_args,
        payload_hash=payload_hash,
        state=PendingActionState.PENDING_APPROVAL,
        created_at=now_dt,
        expires_at=now_dt + timedelta(minutes=10),
    )
    await repo.create_pending_action(pending)
    await repo.transition_pending_action(
        action_id,
        to_state=target_state,
        guest_id=guest_id,
        grant_id=grant_id if target_state == PendingActionState.APPROVED else None,
        now=now_dt,
    )
    token = mint_approval_grant_token(
        payload=ApprovalGrantPayload(
            iss=grant_iss_override or GRANT_ISSUER,
            aud=grant_aud_override or GRANT_AUDIENCE,
            host_id=grant_host_override or CONFIGURED_HOST_ID,
            grant_id=grant_id,
            action_id=action_id,
            idempotency_key=idempotency_key,
            guest_id=grant_guest_override or guest_id,
            room_number=grant_room_override or room_number,
            tool_name=tool_name,
            payload_hash=grant_payload_hash_override or payload_hash,
            expires_at=now_epoch + grant_ttl_seconds,
        ),
        secret=grant_secret,
    )
    return grant_id, token


@pytest.mark.asyncio
async def test_mcp_tool_count_and_strict_schemas(tmp_path: Path) -> None:
    """MCP server exposes 4 strict tools and runs repository lifespan startup/shutdown hooks."""
    captured_repo: SQLiteConciergeRepository | None = None
    async with _running_mcp_server(tmp_path) as (mcp_url, repo, _sec, _clock):
        captured_repo = repo
        assert repo._conn is not None
        client = SpecialistMcpClient(
            specialist_name="booking_specialist",
            mcp_url=mcp_url,
            specialist_secret=BOOKING_SECRET,
        )
        async with client.connect(context_headers=_trusted_headers("G003", "305")) as session:
            raw_tools = await session.list_raw_server_tools()
            names = {tool.name for tool in raw_tools}
            assert names == {
                "get_my_booking",
                "request_booking_action",
                "get_menu_and_status",
                "place_kitchen_order",
            }
            assert len(raw_tools) == 4
            for tool in raw_tools:
                schema = tool.input_schema
                assert schema.get("additionalProperties") is False, f"{tool.name} schema missing additionalProperties:false"
                props = set((schema.get("properties") or {}).keys())
                assert props.isdisjoint(FORBIDDEN_MODEL_ARG_KEYS), f"{tool.name} exposes forbidden identity keys: {props}"
                if tool.name == "request_booking_action":
                    props_map = schema["properties"]
                    assert "HH:MM" in props_map["requested_time"]["description"]
                    assert "YYYY-MM-DD" in props_map["target_date"]["description"]
                if tool.name == "get_menu_and_status":
                    assert "HH:MM" in schema["properties"]["check_time"]["description"]
                if tool.name == "place_kitchen_order":
                    assert schema["properties"]["items"].get("description")
    assert captured_repo is not None
    assert captured_repo._conn is None


@pytest.mark.asyncio
async def test_specialist_allowlists_and_adk_toolset_discovery(tmp_path: Path) -> None:
    """Booking and Kitchen specialists see only their 2 allowed tools and cannot call cross-domain tools."""
    async with _running_mcp_server(tmp_path) as (mcp_url, _repo, _sec, _clock):
        booking_client = SpecialistMcpClient(
            specialist_name="booking_specialist",
            mcp_url=mcp_url,
            specialist_secret=BOOKING_SECRET,
        )
        async with booking_client.connect(context_headers=_trusted_headers("G003", "305")) as session:
            allowed_names = {t.name for t in await session.list_tools()}
            assert allowed_names == {"get_my_booking", "request_booking_action"}
            with pytest.raises(ToolAllowListError) as exc_info:
                await session.call_tool("get_menu_and_status", {})
            assert exc_info.value.error_code == "TOOL_NOT_ALLOWED"
            with pytest.raises(ToolAllowListError):
                await session.call_tool(
                    "place_kitchen_order",
                    {"items": [{"item_id_or_name": "Coffee", "quantity": 1}]},
                )

        kitchen_client = SpecialistMcpClient(
            specialist_name="kitchen_specialist",
            mcp_url=mcp_url,
            specialist_secret=KITCHEN_SECRET,
        )
        async with kitchen_client.connect(context_headers=_trusted_headers("G003", "305")) as session:
            allowed_names = {t.name for t in await session.list_tools()}
            assert allowed_names == {"get_menu_and_status", "place_kitchen_order"}
            with pytest.raises(ToolAllowListError):
                await session.call_tool("get_my_booking", {})
            with pytest.raises(ToolAllowListError):
                await session.call_tool("request_booking_action", {"action": "check_out"})

        # Verify raw ClientSession bypassing SpecialistMcpClient enforces server-side specialist allow-lists.
        async def _call_raw(
            specialist_name: str,
            specialist_secret: str,
            headers_dict: dict[str, str],
            tool_name: str,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            raw_factory = create_signed_mcp_http_client_factory(
                specialist_name=specialist_name,  # type: ignore[arg-type]
                specialist_secret=specialist_secret,
                context_headers_provider=lambda: headers_dict,
            )
            async with raw_factory() as raw_hc:
                async with streamable_http_client(mcp_url, http_client=raw_hc) as (r, w):
                    async with ClientSession(r, w) as raw_sess:
                        await raw_sess.initialize()
                        return _parse_mcp_call_result(await raw_sess.call_tool(tool_name, args))

        # Booking specialist via raw ClientSession cannot invoke Kitchen tools.
        booking_raw_headers = _trusted_headers("G003", "305", execution_phase="validate")
        b_cross_1 = await _call_raw(
            "booking_specialist", BOOKING_SECRET, booking_raw_headers, "get_menu_and_status", {}
        )
        assert b_cross_1["status"] == "error" and b_cross_1["error_code"] == "TOOL_NOT_ALLOWED"
        b_cross_2 = await _call_raw(
            "booking_specialist",
            BOOKING_SECRET,
            booking_raw_headers,
            "place_kitchen_order",
            {"items": [{"item_id_or_name": "Coffee", "quantity": 1}]},
        )
        assert b_cross_2["status"] == "error" and b_cross_2["error_code"] == "TOOL_NOT_ALLOWED"

        # Kitchen specialist via raw ClientSession cannot invoke Booking tools.
        kitchen_raw_headers = _trusted_headers("G003", "305", execution_phase="validate")
        k_cross_1 = await _call_raw(
            "kitchen_specialist", KITCHEN_SECRET, kitchen_raw_headers, "get_my_booking", {}
        )
        assert k_cross_1["status"] == "error" and k_cross_1["error_code"] == "TOOL_NOT_ALLOWED"
        k_cross_2 = await _call_raw(
            "kitchen_specialist", KITCHEN_SECRET, kitchen_raw_headers, "request_booking_action", {"action": "check_out"}
        )
        assert k_cross_2["status"] == "error" and k_cross_2["error_code"] == "TOOL_NOT_ALLOWED"

        # Verify real ADK McpToolset discovery over Streamable HTTP for both specialists.
        booking_toolset = create_specialist_mcp_toolset(
            specialist_name="booking_specialist",
            mcp_url=mcp_url,
            specialist_secret=BOOKING_SECRET,
        )
        kitchen_toolset = create_specialist_mcp_toolset(
            specialist_name="kitchen_specialist",
            mcp_url=mcp_url,
            specialist_secret=KITCHEN_SECRET,
        )
        token = mcp_client_context_headers.set(_trusted_headers("G003", "305"))
        try:
            b_tools = await booking_toolset.get_tools()
            k_tools = await kitchen_toolset.get_tools()
            assert {t.name for t in b_tools} == {"get_my_booking", "request_booking_action"}
            assert {t.name for t in k_tools} == {"get_menu_and_status", "place_kitchen_order"}
        finally:
            mcp_client_context_headers.reset(token)
            await booking_toolset.close()
            await kitchen_toolset.close()


@pytest.mark.asyncio
async def test_identity_override_rejected_client_and_server_schema(tmp_path: Path) -> None:
    """Model-supplied guest_id/room arguments are blocked on client and rejected by server MCP schema."""
    async with _running_mcp_server(tmp_path) as (mcp_url, _repo, _sec, _clock):
        client = SpecialistMcpClient(
            specialist_name="booking_specialist",
            mcp_url=mcp_url,
            specialist_secret=BOOKING_SECRET,
        )
        async with client.connect(context_headers=_trusted_headers("G003", "305")) as session:
            with pytest.raises(IdentityOverrideError) as exc_info:
                await session.call_tool("get_my_booking", {"guest_id": "G004"})
            assert exc_info.value.error_code == "IDENTITY_OVERRIDE_BLOCKED"

            with pytest.raises(IdentityOverrideError):
                await session.call_tool("request_booking_action", {"action": "check_out", "room": "204"})

        # Bypass SpecialistMcpClient via raw MCP ClientSession to prove server-side schema rejects extra args.
        headers = _trusted_headers("G003", "305", execution_phase="validate")
        b_factory = create_signed_mcp_http_client_factory(
            specialist_name="booking_specialist",
            specialist_secret=BOOKING_SECRET,
            context_headers_provider=lambda: headers,
        )
        async with b_factory() as http_client:
            async with streamable_http_client(mcp_url, http_client=http_client) as (r, w):
                async with ClientSession(r, w) as raw_session:
                    await raw_session.initialize()
                    bad_booking = await raw_session.call_tool("get_my_booking", {"guest_id": "G004"})
                    assert bad_booking.is_error is True

        k_factory = create_signed_mcp_http_client_factory(
            specialist_name="kitchen_specialist",
            specialist_secret=KITCHEN_SECRET,
            context_headers_provider=lambda: headers,
        )
        async with k_factory() as http_client:
            async with streamable_http_client(mcp_url, http_client=http_client) as (r, w):
                async with ClientSession(r, w) as raw_session:
                    await raw_session.initialize()
                    bad_order = await raw_session.call_tool(
                        "place_kitchen_order",
                        {
                            "items": [{"item_id_or_name": "Coffee", "quantity": 1}],
                            "room_number": "204",
                        },
                    )
                    assert bad_order.is_error is True


@pytest.mark.asyncio
async def test_booking_tools_validate_grant_enforcement_and_idempotency(tmp_path: Path) -> None:
    """Booking read + validate + grant checks + single execution + idempotent replay over MCP."""
    async with _running_mcp_server(tmp_path) as (mcp_url, repo, _sec, clock):
        client = SpecialistMcpClient(
            specialist_name="booking_specialist",
            mcp_url=mcp_url,
            specialist_secret=BOOKING_SECRET,
        )

        # 1. Read own booking (R1) vs mismatched trusted room (R6 negative isolation).
        async with client.connect(context_headers=_trusted_headers("G003", "305")) as session:
            res = await session.call_tool("get_my_booking", {})
            assert res["status"] == "ok"
            assert res["booking"]["guest_id"] == "G003"
            assert res["booking"]["room"] == "305"
            assert res["booking"]["booking_status"] == "checked-in"

        async with client.connect(context_headers=_trusted_headers("G003", "204")) as session:
            mismatch = await session.call_tool("get_my_booking", {})
            assert mismatch["status"] == "error"
            assert mismatch["error_code"] == "BOOKING_NOT_FOUND"

        # 2. Validate booking action does NOT mutate SQLite.
        async with client.connect(
            context_headers=_trusted_headers("G003", "305", execution_phase="validate")
        ) as session:
            proposal = await session.call_tool(
                "request_booking_action",
                {"action": "check_out", "requested_time": "13:00", "notes": "Late checkout"},
            )
            assert proposal["status"] == "proposal_ready"
            assert proposal["proposal"]["target_booking_status"] == "checked-out"
            assert proposal["proposal"]["requested_time"] == "13:00"
        unchanged = await repo.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
        assert unchanged.status == "checked-in"
        assert unchanged.requested_checkout_time is None

        # 3. Execute without grant -> APPROVAL_GRANT_REQUIRED.
        async with client.connect(
            context_headers=_trusted_headers("G003", "305", execution_phase="execute")
        ) as session:
            no_grant = await session.call_tool(
                "request_booking_action",
                {"action": "check_out", "requested_time": "13:00"},
            )
            assert no_grant["status"] == "error"
            assert no_grant["error_code"] == "APPROVAL_GRANT_REQUIRED"

        # Prepare approved action and signed grant for G003 / 305.
        canonical_args = {
            "action": "check_out",
            "requested_time": "13:00",
            "target_date": None,
            "notes": "Late checkout",
        }
        grant_id, grant_token = await _prepare_approved_action(
            repo,
            action_id="act-book-1",
            idempotency_key="idem-book-1",
            guest_id="G003",
            room_number="305",
            owning_specialist="booking_specialist",
            tool_name="request_booking_action",
            canonical_args=canonical_args,
            summary="Late checkout at 13:00",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
        )

        # 4. Wrong secret / wrong guest / expired / tampered payload grants all fail cleanly.
        _, forged_token = await _prepare_approved_action(
            repo,
            action_id="act-book-forged",
            idempotency_key="idem-book-forged",
            guest_id="G003",
            room_number="305",
            owning_specialist="booking_specialist",
            tool_name="request_booking_action",
            canonical_args=canonical_args,
            summary="Forged",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
            grant_secret="wrong-secret",
            grant_id="grant-forged",
        )
        _, expired_token = await _prepare_approved_action(
            repo,
            action_id="act-book-exp",
            idempotency_key="idem-book-exp",
            guest_id="G003",
            room_number="305",
            owning_specialist="booking_specialist",
            tool_name="request_booking_action",
            canonical_args=canonical_args,
            summary="Expired",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
            grant_id="grant-exp",
            grant_ttl_seconds=-5.0,
        )
        rejected_grant_id, rejected_token = await _prepare_approved_action(
            repo,
            action_id="act-book-rej",
            idempotency_key="idem-book-rej",
            guest_id="G003",
            room_number="305",
            owning_specialist="booking_specialist",
            tool_name="request_booking_action",
            canonical_args=canonical_args,
            summary="Rejected",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
            grant_id="grant-rej",
            target_state=PendingActionState.REJECTED,
        )

        _, bad_iss_token = await _prepare_approved_action(
            repo,
            action_id="act-book-iss",
            idempotency_key="idem-book-iss",
            guest_id="G003",
            room_number="305",
            owning_specialist="booking_specialist",
            tool_name="request_booking_action",
            canonical_args=canonical_args,
            summary="Bad issuer",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
            grant_id="grant-iss",
            grant_iss_override="untrusted-issuer",
        )
        _, bad_aud_token = await _prepare_approved_action(
            repo,
            action_id="act-book-aud",
            idempotency_key="idem-book-aud",
            guest_id="G003",
            room_number="305",
            owning_specialist="booking_specialist",
            tool_name="request_booking_action",
            canonical_args=canonical_args,
            summary="Bad audience",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
            grant_id="grant-aud",
            grant_aud_override="wrong-audience",
        )
        _, bad_host_token = await _prepare_approved_action(
            repo,
            action_id="act-book-host",
            idempotency_key="idem-book-host",
            guest_id="G003",
            room_number="305",
            owning_specialist="booking_specialist",
            tool_name="request_booking_action",
            canonical_args=canonical_args,
            summary="Bad host claim",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
            grant_id="grant-host",
            grant_host_override="rogue-host",
        )

        for bad_action, bad_idem, bad_gid, bad_tok, expected_code in [
            ("act-book-forged", "idem-book-forged", "grant-forged", forged_token, "APPROVAL_GRANT_INVALID"),
            ("act-book-exp", "idem-book-exp", "grant-exp", expired_token, "APPROVAL_GRANT_INVALID"),
            ("act-book-iss", "idem-book-iss", "grant-iss", bad_iss_token, "APPROVAL_GRANT_INVALID"),
            ("act-book-aud", "idem-book-aud", "grant-aud", bad_aud_token, "APPROVAL_GRANT_INVALID"),
            ("act-book-host", "idem-book-host", "grant-host", bad_host_token, "APPROVAL_GRANT_INVALID"),
            ("act-book-1", "idem-book-1", grant_id, grant_token, "APPROVAL_GRANT_INVALID"),  # wrong args tested below
            ("act-book-rej", "idem-book-rej", rejected_grant_id, rejected_token, "APPROVAL_GRANT_INVALID"),  # unsigned against APPROVED grant_id mismatch
        ]:
            call_args = {"action": "check_out", "requested_time": "14:00", "notes": "Late checkout"} if bad_action == "act-book-1" else canonical_args
            if expected_code == "APPROVAL_GRANT_INVALID" and bad_action == "act-book-rej":
                # Mint a valid token signed for the REJECTED action to verify SQLite state-machine enforcement.
                bad_tok = mint_approval_grant_token(
                    payload=ApprovalGrantPayload(
                        grant_id=rejected_grant_id,
                        action_id="act-book-rej",
                        idempotency_key="idem-book-rej",
                        guest_id="G003",
                        room_number="305",
                        tool_name="request_booking_action",
                        payload_hash=compute_payload_hash(canonical_args),
                        expires_at=time.time() + 300.0,
                    ),
                    secret=GRANT_SECRET,
                )
                expected_code = "ACTION_NOT_EXECUTABLE"
            async with client.connect(
                context_headers=_trusted_headers(
                    "G003",
                    "305",
                    execution_phase="execute",
                    action_id=bad_action,
                    idempotency_key=bad_idem,
                    grant_id=bad_gid,
                    grant_token=bad_tok,
                )
            ) as session:
                err = await session.call_tool("request_booking_action", call_args)
                assert err["status"] == "error"
                assert err["error_code"] == expected_code

        # Still unmutated after all failed execute attempts.
        still_unchanged = await repo.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
        assert still_unchanged.status == "checked-in"

        # 5. Execute once with valid grant -> mutates booking; replay -> idempotent_replay=True.
        exec_headers = _trusted_headers(
            "G003",
            "305",
            execution_phase="execute",
            action_id="act-book-1",
            idempotency_key="idem-book-1",
            grant_id=grant_id,
            grant_token=grant_token,
        )
        async with client.connect(context_headers=exec_headers) as session:
            first = await session.call_tool("request_booking_action", canonical_args)
            assert first["status"] == "executed"
            assert first["idempotent_replay"] is False
            assert first["applied_action"] == "check_out"
            assert first["requested_time"] == "13:00"
            assert first["booking"]["booking_status"] == "checked-out"

            replay = await session.call_tool("request_booking_action", canonical_args)
            assert replay["status"] == "executed"
            assert replay["idempotent_replay"] is True
            assert replay["booking"]["booking_status"] == "checked-out"

        # 6. Replaying a consumed grant token against a different action/idempotency key fails closed.
        replayed_grant_headers = _trusted_headers(
            "G003",
            "305",
            execution_phase="execute",
            action_id="act-book-new",
            idempotency_key="idem-book-new",
            grant_id=grant_id,
            grant_token=grant_token,
        )
        async with client.connect(context_headers=replayed_grant_headers) as session:
            grant_replay_err = await session.call_tool("request_booking_action", canonical_args)
            assert grant_replay_err["status"] == "error"
            assert grant_replay_err["error_code"] == "APPROVAL_GRANT_INVALID"


@pytest.mark.asyncio
async def test_kitchen_tools_hours_validation_and_idempotent_stock_decrement(tmp_path: Path) -> None:
    """Menu query in Asia/Kolkata + closed/out-of-stock errors + grant-gated single stock decrement."""
    async with _running_mcp_server(
        tmp_path,
        initial_dt=datetime(2026, 12, 7, 16, 0, tzinfo=KOLKATA_TZ),  # 16:00 IST -> kitchen closed
    ) as (mcp_url, repo, _sec, clock):
        client = SpecialistMcpClient(
            specialist_name="kitchen_specialist",
            mcp_url=mcp_url,
            specialist_secret=KITCHEN_SECRET,
        )

        # 1. Check menu while currently closed (16:00 IST) + check_time="07:00" breakfast filter.
        async with client.connect(context_headers=_trusted_headers("G003", "305")) as session:
            menu = await session.call_tool(
                "get_menu_and_status",
                {"meal_category": "breakfast", "check_time": "07:00"},
            )
            assert menu["status"] == "ok"
            assert menu["is_open_now"] is False
            assert menu["current_meal"] is None
            assert menu["check_time_result"] == {
                "check_time": "07:00",
                "is_open_at_time": True,
                "meal_at_time": "breakfast",
            }
            item_ids = {item["item_id"] for item in menu["items"]}
            assert {"M001", "M002", "M003", "M004", "M005"}.issubset(item_ids)
            assert "M006" not in item_ids

        # 2. Order rejected while kitchen closed (16:00 IST).
        async with client.connect(
            context_headers=_trusted_headers("G003", "305", execution_phase="validate")
        ) as session:
            closed_err = await session.call_tool(
                "place_kitchen_order",
                {"items": [{"item_id_or_name": "Veg Sandwich", "quantity": 1}]},
            )
            assert closed_err["status"] == "error"
            assert closed_err["error_code"] == "KITCHEN_CLOSED"

        # Advance clock +3h -> 19:00 IST (dinner open).
        clock.advance_seconds(3 * 3600)

        # 3. Out-of-stock item rejected without side effects.
        async with client.connect(
            context_headers=_trusted_headers("G003", "305", execution_phase="validate")
        ) as session:
            oos_err = await session.call_tool(
                "place_kitchen_order",
                {"items": [{"item_id_or_name": "Masala Omelette", "quantity": 1}]},
            )
            assert oos_err["status"] == "error"
            assert oos_err["error_code"] == "OUT_OF_STOCK"

        # 4. Validate valid order does NOT decrement stock or create order row.
        order_args = {
            "items": [
                {"item_id_or_name": "Veg Sandwich", "quantity": 2},
                {"item_id_or_name": "Coffee", "quantity": 1},
            ],
            "special_instructions": "Extra napkins",
        }
        async with client.connect(
            context_headers=_trusted_headers("G003", "305", execution_phase="validate")
        ) as session:
            proposal = await session.call_tool("place_kitchen_order", order_args)
            assert proposal["status"] == "proposal_ready"
            assert proposal["proposal"]["total_price"] == pytest.approx(16.0)
            assert sorted(proposal["proposal"]["allergens_present"]) == ["dairy", "gluten"]

        before_items = {item.item_id: item.stock for item in await repo.list_menu_items()}
        assert before_items["M001"] == 8
        assert before_items["M002"] == 15
        assert await repo.count_orders_for_guest("G003") == 0

        # 5. Execute without grant -> blocked; execute with valid grant -> decrements stock once.
        async with client.connect(
            context_headers=_trusted_headers("G003", "305", execution_phase="execute")
        ) as session:
            no_grant = await session.call_tool("place_kitchen_order", order_args)
            assert no_grant["status"] == "error"
            assert no_grant["error_code"] == "APPROVAL_GRANT_REQUIRED"

        grant_id, grant_token = await _prepare_approved_action(
            repo,
            action_id="act-order-1",
            idempotency_key="idem-order-1",
            guest_id="G003",
            room_number="305",
            owning_specialist="kitchen_specialist",
            tool_name="place_kitchen_order",
            canonical_args=order_args,
            summary="2x Veg Sandwich, 1x Coffee",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
        )
        exec_headers = _trusted_headers(
            "G003",
            "305",
            execution_phase="execute",
            action_id="act-order-1",
            idempotency_key="idem-order-1",
            grant_id=grant_id,
            grant_token=grant_token,
        )
        async with client.connect(context_headers=exec_headers) as session:
            executed = await session.call_tool("place_kitchen_order", order_args)
            assert executed["status"] == "executed"
            assert executed["idempotent_replay"] is False
            assert executed["total_price"] == pytest.approx(16.0)

            replay = await session.call_tool("place_kitchen_order", order_args)
            assert replay["status"] == "executed"
            assert replay["idempotent_replay"] is True
            assert replay["order_id"] == executed["order_id"]

        after_items = {item.item_id: item.stock for item in await repo.list_menu_items()}
        assert after_items["M001"] == 6
        assert after_items["M002"] == 14
        assert await repo.count_orders_for_guest("G003") == 1


@pytest.mark.asyncio
async def test_host_hmac_auth_middleware_and_replay_window_security(tmp_path: Path) -> None:
    """Verifies canonical 401 HOST_AUTH_FAILED / HOST_REPLAY_DETECTED and replay window over ASGI."""
    clock = _MutableClock(datetime(2026, 12, 7, 9, 0, tzinfo=KOLKATA_TZ), initial_epoch=1_700_000_000.0)
    repo = SQLiteConciergeRepository(db_path=tmp_path / "hmac.db", data_dir=DATA_DIR)
    await repo.initialize(seed_if_empty=True)
    try:
        sec = McpSecurityConfig(
            configured_host_id=CONFIGURED_HOST_ID,
            host_shared_secret=HOST_SECRET,
            booking_specialist_secret=BOOKING_SECRET,
            kitchen_specialist_secret=KITCHEN_SECRET,
            approval_grant_secret=GRANT_SECRET,
        )
        assert sec.nonce_ttl_seconds == 150
        mcp_server, app, replay_cache = create_mcp_asgi_app(
            repository=repo,
            security_config=sec,
            clock=clock.now_dt,
            epoch_clock=clock.now_epoch,
            manage_repository_lifespan=False,
        )

        # Avoid MCP 421 Misdirected Request by setting base_url to 127.0.0.1 loopback origin.
        transport = httpx.ASGITransport(app=app)
        body = _mcp_init_payload()
        base_ctx = {
            **_trusted_headers("G003", "305", specialist_id="booking_specialist"),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

        async with mcp_server.session_manager.run():
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as client:
                # 1. Missing auth headers -> 401 HOST_AUTH_FAILED.
                r_missing = await client.post("/mcp", content=body, headers=base_ctx)
                assert r_missing.status_code == 401
                assert r_missing.json()["error_code"] == "HOST_AUTH_FAILED"

                # 2. Invalid signature -> 401 HOST_AUTH_FAILED.
                bad_sig_headers = sign_host_headers(
                    method="POST",
                    path="/mcp",
                    body=body,
                    context_headers=base_ctx,
                    secret="wrong-secret-0123456",
                    specialist_id="booking_specialist",
                    timestamp=int(clock.now_epoch()),
                    nonce="nonce-bad-sig",
                )
                r_bad_sig = await client.post("/mcp", content=body, headers=bad_sig_headers)
                assert r_bad_sig.status_code == 401
                assert r_bad_sig.json()["error_code"] == "HOST_AUTH_FAILED"
                assert "signature" in r_bad_sig.json()["message"].lower()
                assert await replay_cache.size() == 0

                # 3. Valid specialist secret + unauthorized X-Host-Id -> 401 HOST_AUTH_FAILED.
                rogue_headers = sign_host_headers(
                    method="POST",
                    path="/mcp",
                    body=body,
                    context_headers=base_ctx,
                    secret=BOOKING_SECRET,
                    specialist_id="booking_specialist",
                    host_id="rogue-host",
                    timestamp=int(clock.now_epoch()),
                    nonce="nonce-rogue",
                )
                r_rogue = await client.post("/mcp", content=body, headers=rogue_headers)
                assert r_rogue.status_code == 401
                assert r_rogue.json()["error_code"] == "HOST_AUTH_FAILED"
                assert "Unauthorized host identity" in r_rogue.json()["message"]
                assert await replay_cache.size() == 0

                # 4. Stale timestamp (>60s skew) -> 401 HOST_AUTH_FAILED.
                stale_headers = sign_host_headers(
                    method="POST",
                    path="/mcp",
                    body=body,
                    context_headers=base_ctx,
                    secret=BOOKING_SECRET,
                    specialist_id="booking_specialist",
                    timestamp=int(clock.now_epoch()) - 61,
                    nonce="nonce-stale",
                )
                r_stale = await client.post("/mcp", content=body, headers=stale_headers)
                assert r_stale.status_code == 401
                assert r_stale.json()["error_code"] == "HOST_AUTH_FAILED"
                assert "timestamp" in r_stale.json()["message"].lower()

                # 5. Concurrent same-nonce race: exactly 1 gets 200 OK, others get 401 HOST_REPLAY_DETECTED.
                concurrent_headers = sign_host_headers(
                    method="POST",
                    path="/mcp",
                    body=body,
                    context_headers=base_ctx,
                    secret=BOOKING_SECRET,
                    specialist_id="booking_specialist",
                    timestamp=int(clock.now_epoch()),
                    nonce="nonce-race",
                )
                responses = await asyncio.gather(
                    *[client.post("/mcp", content=body, headers=concurrent_headers) for _ in range(5)]
                )
                oks = [r for r in responses if r.status_code == 200]
                replays = [
                    r for r in responses
                    if r.status_code == 401 and r.json().get("error_code") == "HOST_REPLAY_DETECTED"
                ]
                assert len(oks) == 1
                assert len(replays) == 4

                # 6. End-of-window replay defense: ts = T+59s accepted at T, still rejected at T+115s,
                #    and pruned cleanly past TTL (T+220s) while timestamp check rejects stale ts.
                future_ts = int(clock.now_epoch()) + 59
                edge_headers = sign_host_headers(
                    method="POST",
                    path="/mcp",
                    body=body,
                    context_headers=base_ctx,
                    secret=BOOKING_SECRET,
                    specialist_id="booking_specialist",
                    timestamp=future_ts,
                    nonce="nonce-edge-window",
                )
                r_first = await client.post("/mcp", content=body, headers=edge_headers)
                assert r_first.status_code == 200

                clock.advance_seconds(115.0)
                r_replayed = await client.post("/mcp", content=body, headers=edge_headers)
                assert r_replayed.status_code == 401
                assert r_replayed.json()["error_code"] == "HOST_REPLAY_DETECTED"

                clock.advance_seconds(105.0)  # now T+220s -> past 150s TTL and past future_ts + 60s
                fresh_headers = sign_host_headers(
                    method="POST",
                    path="/mcp",
                    body=body,
                    context_headers=base_ctx,
                    secret=BOOKING_SECRET,
                    specialist_id="booking_specialist",
                    timestamp=int(clock.now_epoch()),
                    nonce="nonce-fresh",
                )
                r_fresh = await client.post("/mcp", content=body, headers=fresh_headers)
                assert r_fresh.status_code == 200
                assert await replay_cache.size() == 1
                r_after_ttl = await client.post("/mcp", content=body, headers=edge_headers)
                assert r_after_ttl.status_code == 401
                assert r_after_ttl.json()["error_code"] == "HOST_AUTH_FAILED"
                assert "timestamp" in r_after_ttl.json()["message"].lower()

                # 7. Missing or unknown X-Trusted-Specialist-Id fails closed with 401 HOST_AUTH_FAILED.
                ts_now = str(int(clock.now_epoch()))
                for bad_spec, nonce_val in [("", "nonce-missing-spec"), ("rogue_specialist", "nonce-bad-spec")]:
                    canonical_bad = build_canonical_signing_string(
                        host_id=CONFIGURED_HOST_ID,
                        specialist_id=bad_spec,
                        timestamp=ts_now,
                        nonce=nonce_val,
                        method="POST",
                        path="/mcp",
                        request_id="req-test-1",
                        guest_id="G003",
                        room_number="305",
                        execution_phase="",
                        grant_id="",
                        grant_token="",
                        idempotency_key="",
                        action_id="",
                        payload_digest=compute_payload_digest(body),
                    )
                    bad_headers = {
                        **_trusted_headers("G003", "305", specialist_id=bad_spec or None),
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                        "X-Host-Id": CONFIGURED_HOST_ID,
                        "X-Host-Timestamp": ts_now,
                        "X-Host-Nonce": nonce_val,
                        "X-Host-Signature": compute_host_signature(canonical=canonical_bad, secret=BOOKING_SECRET),
                    }
                    r_bad_spec = await client.post("/mcp", content=body, headers=bad_headers)
                    assert r_bad_spec.status_code == 401
                    assert r_bad_spec.json()["error_code"] == "HOST_AUTH_FAILED"
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_sqlite_nonce_replay_persists_across_server_restart(tmp_path: Path) -> None:
    """Durable SQLiteNonceReplayCache blocks concurrent duplicates and post-restart nonce replays."""
    db_path = tmp_path / "durable_nonces.db"
    clock = _MutableClock(datetime(2026, 12, 7, 9, 0, tzinfo=KOLKATA_TZ), initial_epoch=1_700_000_000.0)
    sec = McpSecurityConfig(
        configured_host_id=CONFIGURED_HOST_ID,
        host_shared_secret=HOST_SECRET,
        booking_specialist_secret=BOOKING_SECRET,
        kitchen_specialist_secret=KITCHEN_SECRET,
        approval_grant_secret=GRANT_SECRET,
    )
    body = _mcp_init_payload()
    base_ctx = {
        **_trusted_headers("G003", "305", specialist_id="booking_specialist"),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    signed_headers = sign_host_headers(
        method="POST",
        path="/mcp",
        body=body,
        context_headers=base_ctx,
        secret=BOOKING_SECRET,
        specialist_id="booking_specialist",
        timestamp=int(clock.now_epoch()),
        nonce="durable-restart-nonce",
    )

    # Instance 1: accept first request, reject concurrent duplicate in SQLite.
    repo1 = SQLiteConciergeRepository(db_path=db_path, data_dir=DATA_DIR)
    await repo1.initialize(seed_if_empty=True)
    try:
        mcp1, app1, cache1 = create_mcp_asgi_app(
            repository=repo1,
            security_config=sec,
            clock=clock.now_dt,
            epoch_clock=clock.now_epoch,
            manage_repository_lifespan=False,
        )
        assert isinstance(cache1, SQLiteNonceReplayCache)
        async with mcp1.session_manager.run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app1), base_url="http://127.0.0.1:8001"
            ) as client1:
                results = await asyncio.gather(
                    client1.post("/mcp", content=body, headers=signed_headers),
                    client1.post("/mcp", content=body, headers=signed_headers),
                )
                assert sorted(r.status_code for r in results) == [200, 401]
                assert await cache1.size() == 1
    finally:
        await repo1.close()

    # Instance 2 (simulated server/repository restart on same SQLite DB): nonce replay STILL rejected!
    clock.advance_seconds(10.0)
    repo2 = SQLiteConciergeRepository(db_path=db_path, data_dir=DATA_DIR)
    await repo2.initialize(seed_if_empty=True)
    try:
        mcp2, app2, cache2 = create_mcp_asgi_app(
            repository=repo2,
            security_config=sec,
            clock=clock.now_dt,
            epoch_clock=clock.now_epoch,
            manage_repository_lifespan=False,
        )
        async with mcp2.session_manager.run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app2), base_url="http://127.0.0.1:8001"
            ) as client2:
                replayed = await client2.post("/mcp", content=body, headers=signed_headers)
                assert replayed.status_code == 401
                assert replayed.json()["error_code"] == "HOST_REPLAY_DETECTED"

        clock.advance_seconds(200.0)
        assert await cache2.cleanup_expired() == 1
        assert await cache2.size() == 0
    finally:
        await repo2.close()


@pytest.mark.asyncio
async def test_concurrent_mcp_execute_requests_mutate_once_and_replay(tmp_path: Path) -> None:
    """Two concurrent live MCP execute requests mutate stock once and replay consistently."""
    async with _running_mcp_server(
        tmp_path,
        initial_dt=datetime(2026, 12, 7, 19, 30, tzinfo=KOLKATA_TZ),
    ) as (mcp_url, repo, _sec, clock):
        client = SpecialistMcpClient(
            specialist_name="kitchen_specialist",
            mcp_url=mcp_url,
            specialist_secret=KITCHEN_SECRET,
        )
        order_args = {
            "items": [
                {"item_id_or_name": "Veg Sandwich", "quantity": 2},
                {"item_id_or_name": "Coffee", "quantity": 1},
            ],
            "special_instructions": "Concurrent test",
        }
        grant_id, grant_token = await _prepare_approved_action(
            repo,
            action_id="act-conc-mcp",
            idempotency_key="idem-conc-mcp",
            guest_id="G003",
            room_number="305",
            owning_specialist="kitchen_specialist",
            tool_name="place_kitchen_order",
            canonical_args=order_args,
            summary="Concurrent 2x Veg Sandwich, 1x Coffee",
            now_dt=clock.now_dt(),
            now_epoch=time.time(),
        )
        exec_headers = _trusted_headers(
            "G003",
            "305",
            execution_phase="execute",
            action_id="act-conc-mcp",
            idempotency_key="idem-conc-mcp",
            grant_id=grant_id,
            grant_token=grant_token,
        )

        async def _send_execute() -> dict[str, Any]:
            async with client.connect(context_headers=exec_headers) as session:
                return await session.call_tool("place_kitchen_order", order_args)

        res1, res2 = await asyncio.gather(_send_execute(), _send_execute())
        assert res1["status"] == "executed"
        assert res2["status"] == "executed"
        assert res1["order_id"] == res2["order_id"]
        assert sorted([res1["idempotent_replay"], res2["idempotent_replay"]]) == [False, True]

        items_map = {item.item_id: item.stock for item in await repo.list_menu_items()}
        assert items_map["M001"] == 6  # 8 - 2 once
        assert items_map["M002"] == 14  # 15 - 1 once
        assert await repo.count_orders_for_guest("G003") == 1
        conn = repo._require_conn()
        cur = await conn.execute(
            "SELECT COUNT(*) FROM idempotency_execution_log WHERE idempotency_key = ?;",
            ("idem-conc-mcp",),
        )
        assert (await cur.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_unexpected_internal_error_masked_and_logged_server_side(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Internal tool exceptions log details server-side without leaking secrets or tracebacks to MCP clients."""
    async with _running_mcp_server(tmp_path) as (mcp_url, repo, _sec, _clock):
        async def _boom(*_args, **_kwargs):
            raise RuntimeError("sensitive_token=top-secret-xyz path=C:\\internal\\db.sqlite")

        repo.get_booking_for_trusted_guest = _boom  # type: ignore[method-assign]
        client = SpecialistMcpClient(
            specialist_name="booking_specialist",
            mcp_url=mcp_url,
            specialist_secret=BOOKING_SECRET,
        )
        with caplog.at_level(logging.ERROR, logger="src.mcp_server.server"):
            async with client.connect(context_headers=_trusted_headers("G003", "305")) as session:
                res = await session.call_tool("get_my_booking", {})

        assert res == {
            "status": "error",
            "error_code": "INTERNAL_SERVER_ERROR",
            "message": "An unexpected internal error occurred while processing the request.",
        }
        assert "top-secret-xyz" not in json.dumps(res)
        assert "Traceback" not in json.dumps(res)
        assert any(
            "Unhandled internal error inside MCP tool get_my_booking" in rec.getMessage()
            for rec in caplog.records
        )


@pytest.mark.asyncio
async def test_specialist_identity_cryptographic_isolation(tmp_path: Path) -> None:
    """Proves per-specialist HMAC credentials prevent cross-specialist impersonation."""
    # 1. McpSecurityConfig rejects shared/reused secrets across host, specialists, and grants.
    with pytest.raises(ValidationError, match="must be distinct"):
        McpSecurityConfig(
            host_shared_secret=HOST_SECRET,
            booking_specialist_secret=HOST_SECRET,
            kitchen_specialist_secret=KITCHEN_SECRET,
            approval_grant_secret=GRANT_SECRET,
        )
    with pytest.raises(ValidationError, match="must be distinct"):
        McpSecurityConfig(
            host_shared_secret=HOST_SECRET,
            booking_specialist_secret=BOOKING_SECRET,
            kitchen_specialist_secret=BOOKING_SECRET,
            approval_grant_secret=GRANT_SECRET,
        )

    async with _running_mcp_server(tmp_path) as (mcp_url, _repo, _sec, _clock):
        # 2. Booking credential + booking_specialist succeeds for booking tools.
        b_client = SpecialistMcpClient(
            specialist_name="booking_specialist",
            mcp_url=mcp_url,
            specialist_secret=BOOKING_SECRET,
        )
        async with b_client.connect(context_headers=_trusted_headers("G003", "305")) as session:
            b_res = await session.call_tool("get_my_booking", {})
            assert b_res["status"] == "ok" and b_res["booking"]["room"] == "305"

        # 3. Kitchen credential + kitchen_specialist succeeds for kitchen tools.
        k_client = SpecialistMcpClient(
            specialist_name="kitchen_specialist",
            mcp_url=mcp_url,
            specialist_secret=KITCHEN_SECRET,
        )
        async with k_client.connect(context_headers=_trusted_headers("G003", "305")) as session:
            k_res = await session.call_tool("get_menu_and_status", {})
            assert k_res["status"] == "ok"

        # 4. Cross-specialist and host-secret impersonation attempts MUST fail 401 HOST_AUTH_FAILED.
        body = _mcp_init_payload()
        headers_base = {
            **_trusted_headers("G003", "305"),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        async with httpx.AsyncClient() as http_client:
            impersonation_cases = [
                ("booking_specialist secret claiming kitchen_specialist", BOOKING_SECRET, "kitchen_specialist"),
                ("kitchen_specialist secret claiming booking_specialist", KITCHEN_SECRET, "booking_specialist"),
                ("host_shared_secret claiming booking_specialist", HOST_SECRET, "booking_specialist"),
                ("host_shared_secret claiming kitchen_specialist", HOST_SECRET, "kitchen_specialist"),
            ]
            for desc, secret_used, claimed_spec in impersonation_cases:
                forged_headers = sign_host_headers(
                    method="POST",
                    path="/mcp",
                    body=body,
                    context_headers=headers_base,
                    secret=secret_used,
                    specialist_id=claimed_spec,  # type: ignore[arg-type]
                )
                resp = await http_client.post(mcp_url, content=body, headers=forged_headers)
                assert resp.status_code == 401, f"{desc} unexpectedly returned {resp.status_code}"
                assert resp.json()["error_code"] == "HOST_AUTH_FAILED"

            # 5. Tampering signed X-Trusted-Specialist-Id after signing fails HMAC check.
            tampered_headers = sign_host_headers(
                method="POST",
                path="/mcp",
                body=body,
                context_headers=headers_base,
                secret=BOOKING_SECRET,
                specialist_id="booking_specialist",
            )
            tampered_headers["X-Trusted-Specialist-Id"] = "kitchen_specialist"
            r_tampered = await http_client.post(mcp_url, content=body, headers=tampered_headers)
            assert r_tampered.status_code == 401
            assert r_tampered.json()["error_code"] == "HOST_AUTH_FAILED"
