"""Phase 4 FastAPI Trusted Application Layer and HITL approval integration tests."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Request
import httpx
import pytest

from src.app.api import create_app
from src.app.approval_manager import ApprovalManager
from src.app.config import AppSettings, BudgetConfig
from src.app.context import TrustedContext
from src.app.guards import BudgetTracker
from src.domain.models import PendingActionRecord, PendingActionState, compute_payload_hash
from src.domain.repository import SQLiteConciergeRepository

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
KOLKATA_TZ = ZoneInfo("Asia/Kolkata")


class _MutableAppClock:
    def __init__(self, initial_dt: datetime) -> None:
        self.dt = initial_dt

    def now(self) -> datetime:
        return self.dt

    def advance_seconds(self, seconds: float) -> None:
        self.dt = self.dt + timedelta(seconds=seconds)


def _settings_for(tmp_path: Path, **overrides: Any) -> AppSettings:
    defaults: dict[str, Any] = {
        "db_path": tmp_path / "app.db",
        "data_dir": DATA_DIR,
        "audit_log_path": tmp_path / "audit.jsonl",
        "host_shared_secret": "phase4-host-shared-secret-01",
        "booking_specialist_secret": "phase4-booking-secret-02",
        "kitchen_specialist_secret": "phase4-kitchen-secret-03",
        "approval_grant_secret": "phase4-approval-grant-secret-04",
        "budgets": BudgetConfig(max_model_calls_orchestrator=2),
    }
    defaults.update(overrides)
    return AppSettings(**defaults)


def _principal_from_test_token(request: Request) -> tuple[str, str]:
    """Server-side opaque token mapping simulating authenticated caller sessions in tests."""
    token = request.headers.get("x-test-auth", "tok-g003")
    principals = {
        "tok-g003": ("G003", "305"),
        "tok-g004": ("G004", "204"),
    }
    return principals.get(token, ("G003", "305"))


@pytest.mark.asyncio
async def test_fastapi_lifespan_health_ready_and_shutdown(tmp_path: Path) -> None:
    app = create_app(settings=_settings_for(tmp_path), manage_mcp_server=True)

    # Before lifespan starts -> /health ok, /ready 503.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as pre_client:
        assert (await pre_client.get("/health")).status_code == 200
        assert (await pre_client.get("/ready")).status_code == 503

    async with app.router.lifespan_context(app):
        container = app.state.container
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as live_client:
            ready_resp = await live_client.get("/ready")
            assert ready_resp.status_code == 200
            body = ready_resp.json()
            assert body["status"] == "ready"
            assert body["db_ok"] is True
            assert body["mcp_url"].startswith("http://127.0.0.1:")

    # After lifespan exits -> repository closed and readiness drops to 503.
    assert container.repository._conn is None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as post_client:
        assert (await post_client.get("/ready")).status_code == 503


@pytest.mark.asyncio
async def test_trusted_context_isolation_identity_override_and_budget_exhaustion(tmp_path: Path) -> None:
    async def _budget_test_handler(
        message: str,
        ctx: TrustedContext,
        budget: BudgetTracker,
        _approval_mgr: ApprovalManager,
    ) -> dict[str, Any]:
        if message == "exhaust":
            await budget.consume_model_call("orchestrator")
            await budget.consume_model_call("orchestrator")
            await budget.consume_model_call("orchestrator")  # exceeds limit=2
        return {
            "status": "ok",
            "session_id": ctx.session_id,
            "guest_id": ctx.guest_id,
            "room_number": ctx.room_number,
            "message": f"Handled for {ctx.guest_id}/{ctx.room_number}",
        }

    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=False,
        principal_resolver=_principal_from_test_token,
        turn_handler=_budget_test_handler,
    )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            # 1. Payload identity override rejected (403 IDENTITY_OVERRIDE_BLOCKED).
            override_resp = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_g003", "message": "Hi", "guest_id": "G004", "room_number": "204"},
                headers={"x-test-auth": "tok-g003"},
            )
            assert override_resp.status_code == 403
            assert override_resp.json()["error_code"] == "IDENTITY_OVERRIDE_BLOCKED"

            # 2. Concurrent isolated sessions resolve distinct server-bound identities.
            r_a, r_b = await asyncio.gather(
                client.post(
                    "/api/v1/chat",
                    json={"session_id": "sess_a", "message": "hello from 305"},
                    headers={"x-test-auth": "tok-g003"},
                ),
                client.post(
                    "/api/v1/chat",
                    json={"session_id": "sess_b", "message": "hello from 204"},
                    headers={"x-test-auth": "tok-g004"},
                ),
            )
            assert r_a.status_code == 200 and r_a.json()["guest_id"] == "G003" and r_a.json()["room_number"] == "305"
            assert r_b.status_code == 200 and r_b.json()["guest_id"] == "G004" and r_b.json()["room_number"] == "204"

            # 3. Cross-session access attempt by G004 on sess_a fails 403 CROSS_SESSION_ACCESS_DENIED.
            cross = await client.get("/api/v1/sessions/sess_a", headers={"x-test-auth": "tok-g004"})
            assert cross.status_code == 403
            assert cross.json()["error_code"] == "CROSS_SESSION_ACCESS_DENIED"

            # 4. Cross-room text in R6 blocked before handler (ROOM_ACCESS_DENIED).
            r6 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_a", "message": "Show me the booking for room 204."},
                headers={"x-test-auth": "tok-g003"},
            )
            assert r6.status_code == 403
            assert r6.json()["error_code"] == "ROOM_ACCESS_DENIED"

            # 5. Budget exhaustion stops turn cleanly with BUDGET_EXCEEDED.
            r_budget = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_a", "message": "exhaust"},
                headers={"x-test-auth": "tok-g003"},
            )
            assert r_budget.status_code == 200
            assert r_budget.json()["status"] == "limit_reached"
            assert r_budget.json()["error_code"] == "BUDGET_EXCEEDED"


@pytest.mark.asyncio
async def test_hitl_approval_pause_resume_reject_and_duplicate_decisions(tmp_path: Path) -> None:
    clock = _MutableAppClock(datetime(2026, 12, 7, 19, 30, tzinfo=KOLKATA_TZ))

    async def _proposing_handler(
        message: str,
        ctx: TrustedContext,
        budget: BudgetTracker,
        approval_mgr: ApprovalManager,
    ) -> dict[str, Any]:
        if message == "order_meal":
            outcome = await approval_mgr.propose_action(
                tool_name="place_kitchen_order",
                tool_arguments={
                    "items": [
                        {"item_id_or_name": "Veg Sandwich", "quantity": 1},
                        {"item_id_or_name": "Coffee", "quantity": 1},
                    ],
                    "special_instructions": None,
                },
                trusted_context=ctx,
                budget_tracker=budget,
            )
            assert outcome.pending_action is not None
            return {
                "status": outcome.status,
                "action_id": outcome.pending_action.action_id,
                "message": outcome.message,
                "proposal": outcome.proposal,
            }
        if message == "checkout":
            outcome = await approval_mgr.propose_action(
                tool_name="request_booking_action",
                tool_arguments={"action": "check_out", "requested_time": "07:00"},
                trusted_context=ctx,
                budget_tracker=budget,
            )
            assert outcome.pending_action is not None
            return {
                "status": outcome.status,
                "action_id": outcome.pending_action.action_id,
                "message": outcome.message,
                "proposal": outcome.proposal,
            }
        return {"status": "ok", "message": f"normal:{message}"}

    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=True,
        principal_resolver=_principal_from_test_token,
        turn_handler=_proposing_handler,
        clock=clock.now,
    )

    async with app.router.lifespan_context(app):
        container = app.state.container
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            # 1. Propose kitchen order -> PENDING_APPROVAL, zero stock mutation yet.
            resp_prop = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_hitl", "message": "order_meal"},
                headers={"x-test-auth": "tok-g003"},
            )
            assert resp_prop.status_code == 200
            action_id_1 = resp_prop.json()["action_id"]
            assert resp_prop.json()["status"] == "awaiting_approval"
            stock_before = {it.item_id: it.stock for it in await container.repository.list_menu_items()}
            assert stock_before["M001"] == 8 and stock_before["M002"] == 15

            # 2. Regular chat while paused -> repeats awaiting_approval and consumes 0 tool/model budget.
            resp_paused = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_hitl", "message": "sounds good, go ahead"},
                headers={"x-test-auth": "tok-g003"},
            )
            assert resp_paused.status_code == 200
            assert resp_paused.json()["status"] == "awaiting_approval"
            assert resp_paused.json()["action_id"] == action_id_1
            assert resp_paused.json()["budget_snapshot"]["place_kitchen_order_calls"] == 0

            # 3. Cross-guest approval attempt by G004 is blocked (403 CROSS_SESSION_ACCESS_DENIED).
            resp_hijack = await client.post(
                f"/api/v1/approvals/{action_id_1}",
                json={"session_id": "sess_hitl", "decision": "approve"},
                headers={"x-test-auth": "tok-g004"},
            )
            assert resp_hijack.status_code == 403
            assert resp_hijack.json()["error_code"] == "CROSS_SESSION_ACCESS_DENIED"

            # 4. Concurrent approve race by G003: exactly 1 succeeds, second gets 409 ACTION_ALREADY_DECIDED.
            res_1, res_2 = await asyncio.gather(
                client.post(
                    f"/api/v1/approvals/{action_id_1}",
                    json={"session_id": "sess_hitl", "decision": "approve"},
                    headers={"x-test-auth": "tok-g003"},
                ),
                client.post(
                    f"/api/v1/approvals/{action_id_1}",
                    json={"session_id": "sess_hitl", "decision": "approve"},
                    headers={"x-test-auth": "tok-g003"},
                ),
            )
            codes = sorted([res_1.status_code, res_2.status_code])
            assert codes == [200, 409]
            winner = res_1 if res_1.status_code == 200 else res_2
            loser = res_1 if res_1.status_code == 409 else res_2
            assert winner.json()["status"] == "completed"
            assert winner.json()["execution_result"]["total_price"] == pytest.approx(9.50)
            assert loser.json()["error_code"] == "ACTION_ALREADY_DECIDED"

            # Stock decremented exactly once!
            stock_after = {it.item_id: it.stock for it in await container.repository.list_menu_items()}
            assert stock_after["M001"] == 7 and stock_after["M002"] == 14
            assert await container.repository.count_orders_for_guest("G003") == 1

            # 5. Propose checkout then REJECT -> no mutation, subsequent approve rejected (409).
            resp_chk = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_hitl", "message": "checkout"},
                headers={"x-test-auth": "tok-g003"},
            )
            action_id_2 = resp_chk.json()["action_id"]
            resp_rej = await client.post(
                f"/api/v1/approvals/{action_id_2}",
                json={"session_id": "sess_hitl", "decision": "reject"},
                headers={"x-test-auth": "tok-g003"},
            )
            assert resp_rej.status_code == 200
            assert resp_rej.json()["status"] == "rejected"
            booking = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
            assert booking.status == "checked-in"

            resp_after_rej = await client.post(
                f"/api/v1/approvals/{action_id_2}",
                json={"session_id": "sess_hitl", "decision": "approve"},
                headers={"x-test-auth": "tok-g003"},
            )
            assert resp_after_rej.status_code == 409

            # 6. Chat cancel command unlocks paused action without executing.
            resp_chk2 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_hitl", "message": "checkout"},
                headers={"x-test-auth": "tok-g003"},
            )
            action_id_3 = resp_chk2.json()["action_id"]
            resp_cancel = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_hitl", "message": "cancel"},
                headers={"x-test-auth": "tok-g003"},
            )
            assert resp_cancel.status_code == 200
            assert resp_cancel.json()["status"] == "cancelled"
            pa3 = await container.repository.get_pending_action(action_id_3)
            assert pa3 is not None and pa3.state == PendingActionState.CANCELLED


@pytest.mark.asyncio
async def test_approval_expiry_and_startup_crash_recovery(tmp_path: Path) -> None:
    clock = _MutableAppClock(datetime(2026, 12, 7, 9, 0, tzinfo=KOLKATA_TZ))
    db_path = tmp_path / "recovery.db"

    # Pre-seed an uncommitted EXECUTING action and a committed-log EXECUTING action before startup.
    pre_repo = SQLiteConciergeRepository(db_path=db_path, data_dir=DATA_DIR)
    await pre_repo.initialize(seed_if_empty=True)
    args = {"action": "check_out", "requested_time": "07:00", "target_date": None, "notes": None}
    p_hash = compute_payload_hash(args)
    try:
        # Uncommitted stale EXECUTING action -> should recover to FAILED on startup.
        await pre_repo.create_pending_action(
            PendingActionRecord(
                action_id="act_uncommitted",
                idempotency_key="idem_uncommitted",
                session_id="sess_rec",
                request_id="req_1",
                guest_id="G003",
                room_number="305",
                owning_specialist="booking_specialist",
                tool_name="request_booking_action",
                tool_arguments=args,
                proposal_summary="Stale uncommitted",
                proposal_details={},
                payload_hash=p_hash,
                state=PendingActionState.EXECUTING,
                grant_id="grant_u",
                created_at=clock.now(),
                expires_at=clock.now() + timedelta(minutes=15),
            )
        )
        # Committed-log stale EXECUTING action -> should recover to COMPLETED on startup.
        await pre_repo.create_pending_action(
            PendingActionRecord(
                action_id="act_committed",
                idempotency_key="idem_committed",
                session_id="sess_rec2",
                request_id="req_2",
                guest_id="G004",
                room_number="204",
                owning_specialist="booking_specialist",
                tool_name="request_booking_action",
                tool_arguments=args,
                proposal_summary="Stale committed",
                proposal_details={},
                payload_hash=p_hash,
                state=PendingActionState.EXECUTING,
                grant_id="grant_c",
                created_at=clock.now(),
                expires_at=clock.now() + timedelta(minutes=15),
            )
        )
        async with pre_repo._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO idempotency_execution_log (
                    idempotency_key, action_id, tool_name, guest_id, room_number,
                    payload_hash, grant_id, status, result_json, committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    "idem_committed",
                    "act_committed",
                    "request_booking_action",
                    "G004",
                    "204",
                    p_hash,
                    "grant_c",
                    "executed",
                    '{"applied_action":"check_out","requested_time":"07:00","booking":{"booking_status":"checked-out"}}',
                    clock.now().isoformat(),
                ),
            )
        # Pending action about to expire
        await pre_repo.create_pending_action(
            PendingActionRecord(
                action_id="act_exp_http",
                idempotency_key="idem_exp_http",
                session_id="sess_exp",
                request_id="req_3",
                guest_id="G003",
                room_number="305",
                owning_specialist="booking_specialist",
                tool_name="request_booking_action",
                tool_arguments=args,
                proposal_summary="Expiring action",
                proposal_details={},
                payload_hash=p_hash,
                state=PendingActionState.PENDING_APPROVAL,
                created_at=clock.now(),
                expires_at=clock.now() + timedelta(seconds=30),
            )
        )
    finally:
        await pre_repo.close()

    app = create_app(
        settings=_settings_for(tmp_path, db_path=db_path, approval_ttl_seconds=30),
        manage_mcp_server=False,
        principal_resolver=_principal_from_test_token,
        clock=clock.now,
    )
    async with app.router.lifespan_context(app):
        container = app.state.container
        pa_uncomm = await container.repository.get_pending_action("act_uncommitted")
        pa_comm = await container.repository.get_pending_action("act_committed")
        assert pa_uncomm is not None and pa_uncomm.state == PendingActionState.FAILED
        assert pa_comm is not None and pa_comm.state == PendingActionState.COMPLETED and pa_comm.grant_consumed is True

        # Advance clock past TTL -> approve fails 410 ACTION_EXPIRED and persists EXPIRED.
        clock.advance_seconds(60)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            await client.post("/api/v1/sessions", json={"session_id": "sess_exp"}, headers={"x-test-auth": "tok-g003"})
            resp_exp = await client.post(
                "/api/v1/approvals/act_exp_http",
                json={"session_id": "sess_exp", "decision": "approve"},
                headers={"x-test-auth": "tok-g003"},
            )
            assert resp_exp.status_code == 410
            assert resp_exp.json()["error_code"] == "ACTION_EXPIRED"
        pa_exp = await container.repository.get_pending_action("act_exp_http")
        assert pa_exp is not None and pa_exp.state == PendingActionState.EXPIRED


@pytest.mark.asyncio
async def test_approval_manager_blocks_execution_when_mcp_grant_rejected(tmp_path: Path) -> None:
    """Proves unauthorized / tampered execution attempts never mutate SQLite and mark FAILED cleanly."""
    app = create_app(settings=_settings_for(tmp_path), manage_mcp_server=True)
    async with app.router.lifespan_context(app):
        container = app.state.container
        ctx = TrustedContext(
            guest_id="G003",
            room_number="305",
            session_id="sess_unauth",
            request_id="req_unauth",
            correlation_id="corr_unauth",
        )
        await container.session_store.create_or_get_session(
            session_id="sess_unauth",
            trusted_guest_id="G003",
            trusted_room_number="305",
        )
        tracker = BudgetTracker(config=container.settings.budgets, context=ctx)
        prop = await container.approval_manager.propose_action(
            tool_name="request_booking_action",
            tool_arguments={"action": "check_out", "requested_time": "11:00"},
            trusted_context=ctx,
            budget_tracker=tracker,
        )
        assert prop.pending_action is not None

        # Simulate wrong approval_grant_secret on minting side -> MCP server rejects grant; booking unmutated!
        container.settings.approval_grant_secret = "wrong-minter-secret-for-test-000"
        outcome = await container.approval_manager.decide_action(
            action_id=prop.pending_action.action_id,
            decision="approve",
            trusted_context=ctx,
        )
        assert outcome.status == "failed"
        assert outcome.error_code == "APPROVAL_GRANT_INVALID"
        booking = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
        assert booking.status == "checked-in"


@pytest.mark.asyncio
async def test_post_commit_transport_failure_recovers_without_false_failure_event_and_sanitizes_errors(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Post-commit transport crash reconciles COMPLETED with zero APPROVAL_EXECUTION_FAILED and zero leaked secrets."""
    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=True,
        clock=lambda: datetime(2026, 12, 7, 19, 30, tzinfo=KOLKATA_TZ),
    )
    async with app.router.lifespan_context(app):
        container = app.state.container
        ctx = TrustedContext(
            guest_id="G003",
            room_number="305",
            session_id="sess_rec_ok",
            request_id="req_rec_ok",
            correlation_id="corr_rec_ok",
        )
        await container.session_store.create_or_get_session(
            session_id="sess_rec_ok",
            trusted_guest_id="G003",
            trusted_room_number="305",
        )
        tracker = BudgetTracker(config=container.settings.budgets, context=ctx)
        prop = await container.approval_manager.propose_action(
            tool_name="place_kitchen_order",
            tool_arguments={
                "items": [
                    {"item_id_or_name": "Veg Sandwich", "quantity": 1},
                    {"item_id_or_name": "Coffee", "quantity": 1},
                ],
                "special_instructions": None,
            },
            trusted_context=ctx,
            budget_tracker=tracker,
        )
        assert prop.pending_action is not None

        # Wrap client factory so MCP execute actually commits in SQLite, then simulate transport drop before response return.
        orig_client_fn = container.approval_manager._specialist_client

        class _CrashAfterCommitSession:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
                await self._inner.call_tool(tool_name, arguments)
                raise RuntimeError("http://127.0.0.1:8001/mcp secret=leaked-post-commit C:\\internal\\app.db")

        class _CrashAfterCommitClient:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            @contextlib.asynccontextmanager
            async def connect(self, *, context_headers: dict[str, str]):
                async with self._inner.connect(context_headers=context_headers) as sess:
                    yield _CrashAfterCommitSession(sess)

        container.approval_manager._specialist_client = (  # type: ignore[method-assign]
            lambda name: _CrashAfterCommitClient(orig_client_fn(name))
        )
        with caplog.at_level(logging.ERROR, logger="src.app.approval_manager"):
            outcome = await container.approval_manager.decide_action(
                action_id=prop.pending_action.action_id,
                decision="approve",
                trusted_context=ctx,
            )

        assert outcome.status == "completed"
        assert outcome.idempotent_replay is True
        stock = {it.item_id: it.stock for it in await container.repository.list_menu_items()}
        assert stock["M001"] == 7 and stock["M002"] == 14
        assert await container.repository.count_orders_for_guest("G003") == 1

        # Audit must record IDEMPOTENT_REPLAY_SERVED and ZERO false APPROVAL_EXECUTION_FAILED events!
        assert len(await container.audit_logger.list_events(event_type="APPROVAL_EXECUTION_FAILED")) == 0
        assert len(await container.audit_logger.list_events(event_type="IDEMPOTENT_REPLAY_SERVED")) == 1

        # Verify sensitive URLs, secrets, and DB paths are absent from guest history, audit log, and response.
        history = await container.session_store.get_history(session_id="sess_rec_ok", expected_guest_id="G003")
        audit_dump = json.dumps([ev.model_dump(mode="json") for ev in await container.audit_logger.list_events()])
        for blob in (json.dumps(history), audit_dump, outcome.message):
            assert "leaked-post-commit" not in blob
            assert "127.0.0.1:8001" not in blob
            assert "internal" not in blob
        assert any("MCP execution error" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_pre_commit_transport_exception_sanitized_in_history_audit_and_response(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pre-commit transport exceptions are sanitized in user history/audit/response while logged server-side."""
    app = create_app(settings=_settings_for(tmp_path), manage_mcp_server=True)
    async with app.router.lifespan_context(app):
        container = app.state.container
        ctx = TrustedContext(
            guest_id="G003",
            room_number="305",
            session_id="sess_pre_err",
            request_id="req_pre_err",
            correlation_id="corr_pre_err",
        )
        await container.session_store.create_or_get_session(
            session_id="sess_pre_err",
            trusted_guest_id="G003",
            trusted_room_number="305",
        )
        tracker = BudgetTracker(config=container.settings.budgets, context=ctx)
        prop = await container.approval_manager.propose_action(
            tool_name="request_booking_action",
            tool_arguments={"action": "check_out", "requested_time": "11:00"},
            trusted_context=ctx,
            budget_tracker=tracker,
        )
        assert prop.pending_action is not None

        class _PreCommitCrashClient:
            @contextlib.asynccontextmanager
            async def connect(self, *, context_headers: dict[str, str]):
                raise RuntimeError("Bearer top-secret-xyz http://127.0.0.1:9999/mcp C:\\private\\db.sqlite")
                yield  # pragma: no cover

        container.approval_manager._specialist_client = lambda _name: _PreCommitCrashClient()  # type: ignore[method-assign]
        with caplog.at_level(logging.ERROR, logger="src.app.approval_manager"):
            outcome = await container.approval_manager.decide_action(
                action_id=prop.pending_action.action_id,
                decision="approve",
                trusted_context=ctx,
            )

        assert outcome.status == "failed"
        assert outcome.error_code == "MCP_EXECUTION_ERROR"
        assert "Execution failed before confirmation was received." in outcome.message
        history = await container.session_store.get_history(session_id="sess_pre_err", expected_guest_id="G003")
        audit_events = await container.audit_logger.list_events(event_type="APPROVAL_EXECUTION_FAILED")
        assert len(audit_events) == 1
        audit_dump = json.dumps([ev.model_dump(mode="json") for ev in audit_events])
        for blob in (json.dumps(history), audit_dump, outcome.message):
            assert "top-secret-xyz" not in blob
            assert "127.0.0.1:9999" not in blob
            assert "db.sqlite" not in blob
        assert any("MCP execution error" in rec.getMessage() for rec in caplog.records)
        booking = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
        assert booking.status == "checked-in"
