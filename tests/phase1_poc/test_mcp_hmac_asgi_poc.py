"""TRACK A: Offline HTTP middleware, HMAC, and NonceReplayCache tests using httpx.ASGITransport."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests.phase1_poc.mcp_hmac_poc import (
    CONFIGURED_HOST_ID,
    MCP_HOST_SHARED_SECRET,
    NONCE_TTL_SECONDS,
    NonceReplayCache,
    build_poc_mcp_asgi_app,
    sign_http_headers,
)


def _mcp_init_payload() -> bytes:
    return json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "poc-asgi-test", "version": "0.1"},
        },
    }).encode("utf-8")


@pytest.mark.asyncio
async def test_asgi_unauthorized_host_id_with_valid_secret_is_rejected() -> None:
    """Valid shared secret claiming unauthorized X-Host-Id must be rejected before nonce registration."""
    cache = NonceReplayCache()
    mcp_server, asgi_app = build_poc_mcp_asgi_app(replay_cache=cache)
    body = _mcp_init_payload()
    headers = sign_http_headers(
        method="POST",
        path="/mcp",
        body=body,
        context_headers={"X-Trusted-Request-Id": "req-bad-host"},
        secret=MCP_HOST_SHARED_SECRET,
        host_id="rogue-host",
    )
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "application/json, text/event-stream"

    async with mcp_server.session_manager.run():
        transport = httpx.ASGITransport(app=asgi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as client:
            resp = await client.post("/mcp", content=body, headers=headers)

    assert resp.status_code == 401
    assert resp.json()["error_code"] == "HOST_AUTH_FAILED"
    assert "Unauthorized host identity" in resp.json()["message"]
    assert await cache.size() == 0


@pytest.mark.asyncio
async def test_asgi_invalid_signature_rejected() -> None:
    cache = NonceReplayCache()
    mcp_server, asgi_app = build_poc_mcp_asgi_app(replay_cache=cache)
    body = _mcp_init_payload()
    headers = sign_http_headers(
        method="POST",
        path="/mcp",
        body=body,
        context_headers={"X-Trusted-Request-Id": "req-bad-sig"},
        secret="wrong-secret",
        host_id=CONFIGURED_HOST_ID,
    )
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "application/json, text/event-stream"

    async with mcp_server.session_manager.run():
        transport = httpx.ASGITransport(app=asgi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as client:
            resp = await client.post("/mcp", content=body, headers=headers)

    assert resp.status_code == 401
    assert resp.json()["error_code"] == "HOST_AUTH_FAILED"
    assert await cache.size() == 0


@pytest.mark.asyncio
async def test_asgi_duplicate_and_concurrent_nonce_replay_rejected() -> None:
    cache = NonceReplayCache()
    mcp_server, asgi_app = build_poc_mcp_asgi_app(replay_cache=cache)
    body = _mcp_init_payload()
    headers = sign_http_headers(
        method="POST",
        path="/mcp",
        body=body,
        context_headers={"X-Trusted-Request-Id": "req-replay"},
        nonce="fixed-nonce-1",
    )
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "application/json, text/event-stream"

    conc_headers = sign_http_headers(
        method="POST",
        path="/mcp",
        body=body,
        context_headers={"X-Trusted-Request-Id": "req-concurrent"},
        nonce="concurrent-nonce-1",
    )
    conc_headers["Content-Type"] = "application/json"
    conc_headers["Accept"] = "application/json, text/event-stream"

    async with mcp_server.session_manager.run():
        transport = httpx.ASGITransport(app=asgi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as client:
            r1 = await client.post("/mcp", content=body, headers=headers)
            r2 = await client.post("/mcp", content=body, headers=headers)
            assert r1.status_code == 200
            assert r2.status_code == 401
            assert r2.json()["error_code"] == "HOST_REPLAY_DETECTED"

            res_a, res_b = await asyncio.gather(
                client.post("/mcp", content=body, headers=conc_headers),
                client.post("/mcp", content=body, headers=conc_headers),
            )

    statuses = sorted([res_a.status_code, res_b.status_code])
    assert statuses == [200, 401]
    rejected = res_a if res_a.status_code == 401 else res_b
    assert rejected.json()["error_code"] == "HOST_REPLAY_DETECTED"


@pytest.mark.asyncio
async def test_asgi_end_of_window_replay_and_expired_cleanup_safety() -> None:
    """Verifies >=120s+margin retention protects future-skewed timestamps and safe cleanup."""
    now_box = [1_700_000_000.0]

    def fake_clock() -> float:
        return now_box[0]

    cache = NonceReplayCache(clock=fake_clock)
    assert cache.ttl_seconds == NONCE_TTL_SECONDS
    assert cache.ttl_seconds >= 120

    mcp_server, asgi_app = build_poc_mcp_asgi_app(replay_cache=cache, clock=fake_clock)
    body = _mcp_init_payload()
    future_ts = int(now_box[0]) + 59
    headers = sign_http_headers(
        method="POST",
        path="/mcp",
        body=body,
        context_headers={"X-Trusted-Request-Id": "req-window"},
        timestamp=future_ts,
        nonce="skew-nonce-1",
    )
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "application/json, text/event-stream"

    async with mcp_server.session_manager.run():
        transport = httpx.ASGITransport(app=asgi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as client:
            ok_resp = await client.post("/mcp", content=body, headers=headers)
            assert ok_resp.status_code == 200

            # Advance clock to T + 115s: timestamp (T + 59s) is STILL within +-60s of T + 115s.
            now_box[0] += 115.0
            end_window_replay = await client.post("/mcp", content=body, headers=headers)
            assert end_window_replay.status_code == 401
            assert end_window_replay.json()["error_code"] == "HOST_REPLAY_DETECTED"

            # Advance past NONCE_TTL_SECONDS (T + 151s): cleanup evicts nonce,
            # yet replay still fails timestamp check (151 - 59 = 92 > 60s).
            now_box[0] += 36.0
            evicted = await cache.cleanup_expired()
            assert evicted == 1
            assert await cache.size() == 0

            post_cleanup_replay = await client.post("/mcp", content=body, headers=headers)
            assert post_cleanup_replay.status_code == 401
            assert post_cleanup_replay.json()["error_code"] == "HOST_AUTH_FAILED"
            assert "timestamp" in post_cleanup_replay.json()["message"].lower()
