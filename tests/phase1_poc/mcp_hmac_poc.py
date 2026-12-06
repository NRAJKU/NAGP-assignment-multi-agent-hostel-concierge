"""Minimal isolated Phase 1 PoC: MCPServer + Host HMAC auth + NonceReplayCache."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import hmac
import json
import time
import uuid

import httpx2
from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

CONFIGURED_HOST_ID = "concierge-host"
MCP_HOST_SHARED_SECRET = "phase1-poc-shared-secret-not-for-prod"
MAX_CLOCK_SKEW_SECONDS = 60
NONCE_SAFETY_MARGIN_SECONDS = 30
NONCE_TTL_SECONDS = 2 * MAX_CLOCK_SKEW_SECONDS + NONCE_SAFETY_MARGIN_SECONDS  # 150s >= 120s

# Out-of-band request-scoped headers propagated from host to httpx2 request hook.
poc_mcp_context_headers: ContextVar[dict[str, str] | None] = ContextVar(
    "poc_mcp_context_headers", default=None
)
# Server-side ContextVar populated ONLY after HostHmacAuthMiddleware verifies the HTTP request.
server_verified_headers: ContextVar[dict[str, str] | None] = ContextVar(
    "server_verified_headers", default=None
)
# Observed server-side headers from last authorized tool execution.
last_server_observed_context: dict[str, str] = {}


@dataclass(slots=True)
class NonceEntry:
    registered_at: float
    expires_at: float


class NonceReplayCache:
    """Process-local atomic replay cache keyed by (authenticated_host_id, nonce).

    NOTE: Valid only for single-worker deployments (--workers 1). Multi-worker
    deployments must use a shared replay backend (e.g., SQLite BEGIN IMMEDIATE or
    Redis SET NX EX).
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        max_skew_seconds: int = MAX_CLOCK_SKEW_SECONDS,
        safety_margin_seconds: int = NONCE_SAFETY_MARGIN_SECONDS,
    ) -> None:
        self._clock = clock
        self._max_skew_seconds = max_skew_seconds
        self._safety_margin_seconds = safety_margin_seconds
        self._ttl_seconds = 2 * max_skew_seconds + safety_margin_seconds
        if self._ttl_seconds < 2 * max_skew_seconds:
            raise ValueError("Nonce TTL must be >= 2 * MAX_CLOCK_SKEW_SECONDS")
        self._entries: dict[tuple[str, str], NonceEntry] = {}
        self._lock = asyncio.Lock()

    @property
    def ttl_seconds(self) -> int:
        return self._ttl_seconds

    async def check_and_register(
        self,
        *,
        host_id: str,
        nonce: str,
        timestamp: float,
    ) -> bool:
        """Atomically verify nonce has not been seen and register it.

        Returns True if accepted (newly registered), False if replayed.
        """
        async with self._lock:
            now = self._clock()
            self._evict_expired_locked(now)
            key = (host_id, nonce)
            if key in self._entries:
                return False
            expires_at = max(
                now + self._ttl_seconds,
                timestamp + self._max_skew_seconds + self._safety_margin_seconds,
            )
            self._entries[key] = NonceEntry(registered_at=now, expires_at=expires_at)
            return True

    async def cleanup_expired(self) -> int:
        async with self._lock:
            return self._evict_expired_locked(self._clock())

    def _evict_expired_locked(self, now: float) -> int:
        expired_keys = [
            key for key, entry in self._entries.items() if now >= entry.expires_at
        ]
        for key in expired_keys:
            del self._entries[key]
        return len(expired_keys)

    async def size(self) -> int:
        async with self._lock:
            return len(self._entries)


def compute_payload_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def build_canonical_signing_string(
    *,
    host_id: str,
    timestamp: str,
    nonce: str,
    method: str,
    path: str,
    request_id: str,
    guest_id: str,
    room_number: str,
    execution_phase: str,
    payload_digest: str,
) -> str:
    return "|".join([
        host_id,
        timestamp,
        nonce,
        method.upper(),
        path,
        request_id,
        guest_id,
        room_number,
        execution_phase,
        payload_digest,
    ])


def compute_host_signature(*, canonical: str, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def sign_http_headers(
    *,
    method: str,
    path: str,
    body: bytes,
    context_headers: dict[str, str],
    secret: str = MCP_HOST_SHARED_SECRET,
    host_id: str = CONFIGURED_HOST_ID,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    nc = uuid.uuid4().hex if nonce is None else nonce
    digest = compute_payload_digest(body)
    canonical = build_canonical_signing_string(
        host_id=host_id,
        timestamp=ts,
        nonce=nc,
        method=method,
        path=path,
        request_id=context_headers.get("X-Trusted-Request-Id", ""),
        guest_id=context_headers.get("X-Trusted-Guest-Id", ""),
        room_number=context_headers.get("X-Trusted-Room-Number", ""),
        execution_phase=context_headers.get("X-Execution-Phase", ""),
        payload_digest=digest,
    )
    signature = compute_host_signature(canonical=canonical, secret=secret)
    return {
        **context_headers,
        "X-Host-Id": host_id,
        "X-Host-Timestamp": ts,
        "X-Host-Nonce": nc,
        "X-Host-Signature": signature,
    }


class HostHmacAuthMiddleware(BaseHTTPMiddleware):
    """Verifies HMAC signature, CONFIGURED_HOST_ID, timestamp skew, and NonceReplayCache."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        replay_cache: NonceReplayCache,
        secret: str = MCP_HOST_SHARED_SECRET,
        configured_host_id: str = CONFIGURED_HOST_ID,
        clock: Callable[[], float] = time.time,
        max_skew_seconds: int = MAX_CLOCK_SKEW_SECONDS,
    ) -> None:
        super().__init__(app)
        self._replay_cache = replay_cache
        self._secret = secret
        self._configured_host_id = configured_host_id
        self._clock = clock
        self._max_skew_seconds = max_skew_seconds

    async def dispatch(self, request: Request, call_next):
        if request.url.path != "/mcp":
            return await call_next(request)

        body = await request.body()
        host_id = request.headers.get("x-host-id", "")
        timestamp_raw = request.headers.get("x-host-timestamp", "")
        nonce = request.headers.get("x-host-nonce", "")
        signature = request.headers.get("x-host-signature", "")

        if not host_id or not timestamp_raw or not nonce or not signature:
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Missing host auth headers"},
            )

        canonical = build_canonical_signing_string(
            host_id=host_id,
            timestamp=timestamp_raw,
            nonce=nonce,
            method=request.method,
            path=request.url.path,
            request_id=request.headers.get("x-trusted-request-id", ""),
            guest_id=request.headers.get("x-trusted-guest-id", ""),
            room_number=request.headers.get("x-trusted-room-number", ""),
            execution_phase=request.headers.get("x-execution-phase", ""),
            payload_digest=compute_payload_digest(body),
        )
        expected_sig = compute_host_signature(canonical=canonical, secret=self._secret)

        # 1. Verify HMAC signature first.
        if not hmac.compare_digest(signature, expected_sig):
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Invalid host HMAC signature"},
            )

        # 2. Compare X-Host-Id against single CONFIGURED_HOST_ID.
        if not hmac.compare_digest(host_id, self._configured_host_id):
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Unauthorized host identity"},
            )

        # 3. Verify timestamp within +-MAX_CLOCK_SKEW_SECONDS.
        try:
            ts_val = float(timestamp_raw)
        except ValueError:
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Malformed host timestamp"},
            )
        now = self._clock()
        if abs(now - ts_val) > self._max_skew_seconds:
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Stale or future host timestamp"},
            )

        # 4. Atomic check-and-register nonce.
        accepted = await self._replay_cache.check_and_register(
            host_id=host_id,
            nonce=nonce,
            timestamp=ts_val,
        )
        if not accepted:
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_REPLAY_DETECTED", "message": "Replayed host nonce"},
            )

        # 5. Only now are signed request headers trusted.
        verified = {
            "host_id": host_id,
            "request_id": request.headers.get("x-trusted-request-id", ""),
            "guest_id": request.headers.get("x-trusted-guest-id", ""),
            "room_number": request.headers.get("x-trusted-room-number", ""),
            "execution_phase": request.headers.get("x-execution-phase", ""),
        }
        request.state.verified_headers = verified
        token = server_verified_headers.set(verified)
        try:
            return await call_next(request)
        finally:
            server_verified_headers.reset(token)


def create_signed_mcp_http_client_factory(
    *,
    secret: str = MCP_HOST_SHARED_SECRET,
    host_id: str = CONFIGURED_HOST_ID,
):
    """Returns an httpx2 AsyncClient factory for ADK StreamableHTTPConnectionParams."""

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
    ) -> httpx2.AsyncClient:
        async def sign_request(request: httpx2.Request) -> None:
            body = await request.aread()
            ctx_headers = poc_mcp_context_headers.get() or {}
            merged_ctx = {**(headers or {}), **ctx_headers}
            signed = sign_http_headers(
                method=request.method,
                path=request.url.path,
                body=body,
                context_headers=merged_ctx,
                secret=secret,
                host_id=host_id,
            )
            for k, v in signed.items():
                request.headers[k] = v

        client_kwargs: dict[str, object] = {
            "event_hooks": {"request": [sign_request]},
        }
        if timeout is not None:
            client_kwargs["timeout"] = timeout
        if headers is not None:
            client_kwargs["headers"] = headers
        if auth is not None:
            client_kwargs["auth"] = auth
        return httpx2.AsyncClient(**client_kwargs)  # type: ignore[arg-type]

    return factory


def build_poc_mcp_asgi_app(
    *,
    replay_cache: NonceReplayCache,
    clock: Callable[[], float] = time.time,
) -> tuple[MCPServer, Starlette]:
    """Builds a minimal 1-tool MCPServer wrapped with HostHmacAuthMiddleware."""
    mcp_server = MCPServer("phase1-poc-mcp")

    @mcp_server.tool()
    async def poc_echo_action(message: str) -> str:
        """Minimal neutral PoC tool verifying MCP wire transport & signed context."""
        verified = server_verified_headers.get() or {}
        last_server_observed_context.clear()
        last_server_observed_context.update(verified)
        return json.dumps({
            "status": "ok",
            "echo": message,
            "observed_host": verified.get("host_id", ""),
            "observed_guest": verified.get("guest_id", ""),
            "observed_phase": verified.get("execution_phase", ""),
        })

    starlette_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
    )
    starlette_app.add_middleware(
        HostHmacAuthMiddleware,
        replay_cache=replay_cache,
        clock=clock,
    )
    return mcp_server, starlette_app
