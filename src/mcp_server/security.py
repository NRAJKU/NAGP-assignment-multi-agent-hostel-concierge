"""Host-to-MCP cryptographic authentication, nonce replay protection, and signed approval grants."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import json
import time
from typing import TYPE_CHECKING, Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

if TYPE_CHECKING:
    from src.domain.repository import SQLiteConciergeRepository

CONFIGURED_HOST_ID = "concierge-host"
GRANT_ISSUER = "sunrise-concierge-host"
GRANT_AUDIENCE = "sunrise-concierge-mcp"
MAX_CLOCK_SKEW_SECONDS = 60
NONCE_SAFETY_MARGIN_SECONDS = 30

SpecialistName = Literal["booking_specialist", "kitchen_specialist"]

SPECIALIST_TOOL_ALLOWLISTS: dict[SpecialistName, frozenset[str]] = {
    "booking_specialist": frozenset({"get_my_booking", "request_booking_action"}),
    "kitchen_specialist": frozenset({"get_menu_and_status", "place_kitchen_order"}),
}

FORBIDDEN_MODEL_ARG_KEYS: frozenset[str] = frozenset({
    "guest_id",
    "room",
    "room_number",
    "specialist_id",
    "specialist_name",
    "execution_phase",
    "approval_grant_id",
    "approval_grant_token",
    "idempotency_key",
    "action_id",
})


class McpSecurityConfig(BaseModel):
    """Typed security settings for per-specialist Host-to-MCP HMAC auth and approval grants."""

    model_config = ConfigDict(extra="forbid")

    configured_host_id: str = Field(default=CONFIGURED_HOST_ID, min_length=1)
    host_shared_secret: str = Field(min_length=16)
    booking_specialist_secret: str = Field(min_length=16)
    kitchen_specialist_secret: str = Field(min_length=16)
    approval_grant_secret: str = Field(min_length=16)
    max_clock_skew_seconds: int = Field(default=MAX_CLOCK_SKEW_SECONDS, ge=1)
    nonce_safety_margin_seconds: int = Field(default=NONCE_SAFETY_MARGIN_SECONDS, ge=0)
    nonce_ttl_seconds: int = Field(default=2 * MAX_CLOCK_SKEW_SECONDS + NONCE_SAFETY_MARGIN_SECONDS)

    @model_validator(mode="after")
    def _validate_security_invariants(self) -> McpSecurityConfig:
        min_ttl = 2 * self.max_clock_skew_seconds
        if self.nonce_ttl_seconds < min_ttl:
            raise ValueError(
                f"nonce_ttl_seconds ({self.nonce_ttl_seconds}) must be >= 2 * max_clock_skew_seconds ({min_ttl})"
            )
        secrets = [
            ("host_shared_secret", self.host_shared_secret),
            ("booking_specialist_secret", self.booking_specialist_secret),
            ("kitchen_specialist_secret", self.kitchen_specialist_secret),
            ("approval_grant_secret", self.approval_grant_secret),
        ]
        for idx, (name_a, val_a) in enumerate(secrets):
            for name_b, val_b in secrets[idx + 1 :]:
                if hmac.compare_digest(val_a, val_b):
                    raise ValueError(f"{name_a} and {name_b} must be distinct.")
        return self

    def secret_for_specialist(self, specialist_id: str) -> str | None:
        if specialist_id == "booking_specialist":
            return self.booking_specialist_secret
        if specialist_id == "kitchen_specialist":
            return self.kitchen_specialist_secret
        return None


@dataclass(frozen=True, slots=True)
class VerifiedMcpRequestContext:
    """Out-of-band trusted request context bound only after HMAC + host + replay verification."""

    host_id: str
    specialist_id: str
    request_id: str
    guest_id: str
    room_number: str
    execution_phase: str
    approval_grant_id: str
    approval_grant_token: str
    idempotency_key: str
    action_id: str


server_verified_context: ContextVar[VerifiedMcpRequestContext | None] = ContextVar(
    "server_verified_context", default=None
)


@dataclass(slots=True)
class _NonceEntry:
    registered_at: float
    expires_at: float


class NonceReplayCache:
    """Atomic replay cache keyed strictly by (authenticated_host_id, nonce).

    Single-worker local deployment uses asyncio.Lock in memory; multi-worker
    deployments must back this contract with a shared transactional store
    (e.g., SQLite BEGIN IMMEDIATE or Redis SET NX EX).
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        max_skew_seconds: int = MAX_CLOCK_SKEW_SECONDS,
        safety_margin_seconds: int = NONCE_SAFETY_MARGIN_SECONDS,
        ttl_seconds: int | None = None,
    ) -> None:
        self._clock = clock
        self._max_skew_seconds = max_skew_seconds
        self._safety_margin_seconds = safety_margin_seconds
        self._ttl_seconds = (
            ttl_seconds if ttl_seconds is not None else 2 * max_skew_seconds + safety_margin_seconds
        )
        if self._ttl_seconds < 2 * max_skew_seconds:
            raise ValueError("Nonce TTL must be >= 2 * max_skew_seconds")
        self._entries: dict[tuple[str, str], _NonceEntry] = {}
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
        """Atomically verifies (host_id, nonce) has not been used and registers it."""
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
            self._entries[key] = _NonceEntry(registered_at=now, expires_at=expires_at)
            return True

    async def cleanup_expired(self) -> int:
        async with self._lock:
            return self._evict_expired_locked(self._clock())

    def _evict_expired_locked(self, now: float) -> int:
        expired = [k for k, entry in self._entries.items() if now >= entry.expires_at]
        for k in expired:
            del self._entries[k]
        return len(expired)

    async def size(self) -> int:
        async with self._lock:
            return len(self._entries)


class SQLiteNonceReplayCache:
    """Durable SQLite-backed replay cache keyed strictly by (authenticated_host_id, nonce)."""

    def __init__(
        self,
        *,
        repository: SQLiteConciergeRepository,
        clock: Callable[[], float] = time.time,
        max_skew_seconds: int = MAX_CLOCK_SKEW_SECONDS,
        safety_margin_seconds: int = NONCE_SAFETY_MARGIN_SECONDS,
        ttl_seconds: int | None = None,
    ) -> None:
        self._repo = repository
        self._clock = clock
        self._max_skew_seconds = max_skew_seconds
        self._safety_margin_seconds = safety_margin_seconds
        self._ttl_seconds = (
            ttl_seconds if ttl_seconds is not None else 2 * max_skew_seconds + safety_margin_seconds
        )
        if self._ttl_seconds < 2 * max_skew_seconds:
            raise ValueError("Nonce TTL must be >= 2 * max_clock_skew_seconds")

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
        now = self._clock()
        expires_at = max(
            now + self._ttl_seconds,
            timestamp + self._max_skew_seconds + self._safety_margin_seconds,
        )
        return await self._repo.check_and_register_mcp_nonce(
            host_id=host_id,
            nonce=nonce,
            now_epoch=now,
            expires_at=expires_at,
        )

    async def cleanup_expired(self) -> int:
        return await self._repo.cleanup_expired_mcp_nonces(now_epoch=self._clock())

    async def size(self) -> int:
        return await self._repo.count_mcp_nonces()


def compute_payload_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def build_canonical_signing_string(
    *,
    host_id: str,
    specialist_id: str,
    timestamp: str,
    nonce: str,
    method: str,
    path: str,
    request_id: str,
    guest_id: str,
    room_number: str,
    execution_phase: str,
    grant_id: str,
    grant_token: str,
    idempotency_key: str,
    action_id: str,
    payload_digest: str,
) -> str:
    return "|".join([
        host_id,
        specialist_id,
        timestamp,
        nonce,
        method.upper(),
        path,
        request_id,
        guest_id,
        room_number,
        execution_phase,
        grant_id,
        grant_token,
        idempotency_key,
        action_id,
        payload_digest,
    ])


def compute_host_signature(*, canonical: str, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def sign_host_headers(
    *,
    method: str,
    path: str,
    body: bytes,
    context_headers: dict[str, str],
    secret: str,
    specialist_id: SpecialistName,
    host_id: str = CONFIGURED_HOST_ID,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Signs outbound HTTP headers for an authenticated specialist over Host-to-MCP transport."""
    if specialist_id not in SPECIALIST_TOOL_ALLOWLISTS:
        raise ValueError(f"Unknown specialist {specialist_id!r}")
    merged_context = {**context_headers, "X-Trusted-Specialist-Id": specialist_id}
    ts = str(int(time.time()) if timestamp is None else timestamp)
    nc = uuid.uuid4().hex if nonce is None else nonce
    canonical = build_canonical_signing_string(
        host_id=host_id,
        specialist_id=specialist_id,
        timestamp=ts,
        nonce=nc,
        method=method,
        path=path,
        request_id=merged_context.get("X-Trusted-Request-Id", ""),
        guest_id=merged_context.get("X-Trusted-Guest-Id", ""),
        room_number=merged_context.get("X-Trusted-Room-Number", ""),
        execution_phase=merged_context.get("X-Execution-Phase", ""),
        grant_id=merged_context.get("X-Approval-Grant-Id", ""),
        grant_token=merged_context.get("X-Approval-Grant-Token", ""),
        idempotency_key=merged_context.get("X-Idempotency-Key", ""),
        action_id=merged_context.get("X-Pending-Action-Id", ""),
        payload_digest=compute_payload_digest(body),
    )
    signature = compute_host_signature(canonical=canonical, secret=secret)
    return {
        **merged_context,
        "X-Host-Id": host_id,
        "X-Host-Timestamp": ts,
        "X-Host-Nonce": nc,
        "X-Host-Signature": signature,
    }


class ApprovalGrantPayload(BaseModel):
    """Signed single-action approval grant payload verified by the MCP server on execute."""

    model_config = ConfigDict(extra="forbid")

    iss: str = Field(default=GRANT_ISSUER, min_length=1)
    aud: str = Field(default=GRANT_AUDIENCE, min_length=1)
    host_id: str = Field(default=CONFIGURED_HOST_ID, min_length=1)
    grant_id: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    guest_id: str = Field(min_length=1)
    room_number: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    payload_hash: str = Field(min_length=1)
    expires_at: float


def mint_approval_grant_token(
    *,
    payload: ApprovalGrantPayload,
    secret: str,
) -> str:
    raw = payload.model_dump_json().encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_approval_grant_token(
    *,
    token: str,
    secret: str,
    expected_grant_id: str,
    expected_action_id: str,
    expected_idempotency_key: str,
    expected_guest_id: str,
    expected_room_number: str,
    expected_tool_name: str,
    expected_payload_hash: str,
    expected_host_id: str = CONFIGURED_HOST_ID,
    expected_iss: str = GRANT_ISSUER,
    expected_aud: str = GRANT_AUDIENCE,
    now_epoch: float | None = None,
) -> ApprovalGrantPayload:
    """Verifies grant token HMAC, expiry, issuer/audience/host, and exact action/guest/payload binding."""
    if not token or "." not in token:
        raise ValueError("Malformed approval grant token.")
    b64, sig = token.split(".", 1)
    expected_sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise ValueError("Invalid approval grant signature.")

    try:
        decoded = base64.urlsafe_b64decode(b64.encode("ascii"))
        payload = ApprovalGrantPayload.model_validate_json(decoded)
    except Exception as exc:
        raise ValueError("Corrupt approval grant payload.") from exc

    now_val = time.time() if now_epoch is None else now_epoch
    if now_val > payload.expires_at:
        raise ValueError("Approval grant token has expired.")

    if (
        not hmac.compare_digest(payload.iss, expected_iss)
        or not hmac.compare_digest(payload.aud, expected_aud)
        or not hmac.compare_digest(payload.host_id, expected_host_id)
        or not hmac.compare_digest(payload.grant_id, expected_grant_id)
        or not hmac.compare_digest(payload.action_id, expected_action_id)
        or not hmac.compare_digest(payload.idempotency_key, expected_idempotency_key)
        or not hmac.compare_digest(payload.guest_id, expected_guest_id)
        or not hmac.compare_digest(payload.room_number, expected_room_number)
        or not hmac.compare_digest(payload.tool_name, expected_tool_name)
        or not hmac.compare_digest(payload.payload_hash, expected_payload_hash)
    ):
        raise ValueError("Approval grant binding mismatch.")

    return payload


class HostHmacAuthMiddleware(BaseHTTPMiddleware):
    """Verifies Host HMAC signature, CONFIGURED_HOST_ID, timestamp skew, and replay cache."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        config: McpSecurityConfig,
        replay_cache: NonceReplayCache | SQLiteNonceReplayCache,
        mcp_path: str = "/mcp",
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(app)
        self._config = config
        self._replay_cache = replay_cache
        self._mcp_path = mcp_path
        self._clock = clock

    async def dispatch(self, request: Request, call_next):
        if request.url.path != self._mcp_path:
            return await call_next(request)

        body = await request.body()
        host_id = request.headers.get("x-host-id", "")
        specialist_id = request.headers.get("x-trusted-specialist-id", "")
        timestamp_raw = request.headers.get("x-host-timestamp", "")
        nonce = request.headers.get("x-host-nonce", "")
        signature = request.headers.get("x-host-signature", "")

        if not host_id or not specialist_id or not timestamp_raw or not nonce or not signature:
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Missing host or specialist auth headers"},
            )

        specialist_secret = self._config.secret_for_specialist(specialist_id)
        if specialist_secret is None:
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Unauthorized specialist identity"},
            )

        request_id = request.headers.get("x-trusted-request-id", "")
        guest_id = request.headers.get("x-trusted-guest-id", "")
        room_number = request.headers.get("x-trusted-room-number", "")
        execution_phase = request.headers.get("x-execution-phase", "")
        grant_id = request.headers.get("x-approval-grant-id", "")
        grant_token = request.headers.get("x-approval-grant-token", "")
        idempotency_key = request.headers.get("x-idempotency-key", "")
        action_id = request.headers.get("x-pending-action-id", "")

        canonical = build_canonical_signing_string(
            host_id=host_id,
            specialist_id=specialist_id,
            timestamp=timestamp_raw,
            nonce=nonce,
            method=request.method,
            path=request.url.path,
            request_id=request_id,
            guest_id=guest_id,
            room_number=room_number,
            execution_phase=execution_phase,
            grant_id=grant_id,
            grant_token=grant_token,
            idempotency_key=idempotency_key,
            action_id=action_id,
            payload_digest=compute_payload_digest(body),
        )
        expected_sig = compute_host_signature(
            canonical=canonical,
            secret=specialist_secret,
        )

        # 1. Verify HMAC signature against the claimed specialist's distinct credential.
        if not hmac.compare_digest(signature, expected_sig):
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Invalid host HMAC signature"},
            )

        # 2. Compare X-Host-Id against single CONFIGURED_HOST_ID.
        if not hmac.compare_digest(host_id, self._config.configured_host_id):
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Unauthorized host identity"},
            )

        # 3. Verify timestamp within +-max_clock_skew_seconds.
        try:
            ts_val = float(timestamp_raw)
        except ValueError:
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Malformed host timestamp"},
            )
        now = self._clock()
        if abs(now - ts_val) > self._config.max_clock_skew_seconds:
            return JSONResponse(
                status_code=401,
                content={"error_code": "HOST_AUTH_FAILED", "message": "Stale or future host timestamp"},
            )

        # 4. Atomic check-and-register nonce keyed by (authenticated_host_id, nonce).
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

        # 5. Only after all checks succeed, trust signed request headers.
        verified = VerifiedMcpRequestContext(
            host_id=host_id,
            specialist_id=specialist_id,
            request_id=request_id,
            guest_id=guest_id,
            room_number=room_number,
            execution_phase=execution_phase,
            approval_grant_id=grant_id,
            approval_grant_token=grant_token,
            idempotency_key=idempotency_key,
            action_id=action_id,
        )
        request.state.verified_context = verified
        token = server_verified_context.set(verified)
        try:
            return await call_next(request)
        finally:
            server_verified_context.reset(token)


def utc_now_epoch() -> float:
    return datetime.now(UTC).timestamp()
