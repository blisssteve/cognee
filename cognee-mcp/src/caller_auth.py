"""Opt-in per-caller inbound authentication and credential passthrough helpers.

Enabled only when ``MCP_REQUIRE_CALLER_AUTH`` is truthy (``1``, ``true``, ``yes``).
Raw credentials are never persisted in caches or emitted in logs.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar

_caller_credential: ContextVar[tuple[str, str] | None] = ContextVar(
    "cognee_mcp_caller_credential",
    default=None,
)


def is_caller_auth_required() -> bool:
    """Return True when inbound per-caller authentication is enabled."""
    return os.getenv("MCP_REQUIRE_CALLER_AUTH", "").strip().lower() in ("1", "true", "yes")


def _decode_header_part(value: bytes | bytearray | str) -> str:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("latin-1")
    return str(value)


def _iter_header_pairs(
    headers: Mapping[str, str] | Iterable[tuple[bytes, bytes]] | None,
) -> Iterator[tuple[str, str]]:
    if not headers:
        return
    if isinstance(headers, Mapping):
        for raw_name, raw_value in headers.items():
            yield _decode_header_part(raw_name).lower(), _decode_header_part(raw_value)
        return
    for raw_name, raw_value in headers:
        yield _decode_header_part(raw_name).lower(), _decode_header_part(raw_value)


def extract_header_value(
    headers: Mapping[str, str] | Iterable[tuple[bytes, bytes]] | None,
    name: str,
) -> str | None:
    """Case-insensitively extract the first non-empty stripped value for ``name``."""
    target = name.lower()
    for key, value in _iter_header_pairs(headers):
        if key == target:
            stripped = value.strip()
            if stripped:
                return stripped
    return None


def extract_caller_credential(
    headers: Mapping[str, str] | Iterable[tuple[bytes, bytes]] | None,
) -> tuple[str, str] | None:
    """Extract caller credential from HTTP/ASGI headers.

    Prefers a non-empty stripped ``X-Api-Key`` header (``(token, "x-api-key")``).
    Otherwise accepts ``Authorization: Bearer <token>`` (case-insensitive scheme)
    when the stripped token is non-empty (``(token, "bearer")``).
    Returns ``None`` when neither is present.
    """
    api_key: str | None = None
    bearer_token: str | None = None

    for key, value in _iter_header_pairs(headers):
        if key == "x-api-key" and api_key is None:
            stripped = value.strip()
            if stripped:
                api_key = stripped
        elif key == "authorization" and bearer_token is None:
            stripped = value.strip()
            if len(stripped) > 7 and stripped[:7].lower() == "bearer ":
                token = stripped[7:].strip()
                if token:
                    bearer_token = token

    if api_key is not None:
        return (api_key, "x-api-key")
    if bearer_token is not None:
        return (bearer_token, "bearer")
    return None


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest of a raw token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_credential(token: str, scheme: str) -> str:
    """Return the SHA-256 hex digest of ``"{scheme}:{token}"``."""
    return hashlib.sha256(f"{scheme}:{token}".encode("utf-8")).hexdigest()


@contextmanager
def caller_credential_scope(credential: tuple[str, str] | None) -> Iterator[None]:
    """Bind a caller credential for the duration of the context."""
    reset_token = _caller_credential.set(credential)
    try:
        yield
    finally:
        _caller_credential.reset(reset_token)


def get_active_caller_credential() -> tuple[str, str] | None:
    """Resolve the active caller credential for the current execution context.

    Checks FastMCP's current HTTP request headers first (if available and inside
    an HTTP request), then falls back to the ``ContextVar`` managed by
    ``caller_credential_scope``.
    """
    headers: Mapping[str, str] = {}
    try:
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers(include_all=True) or {}
    except Exception:
        headers = {}

    credential = extract_caller_credential(headers)
    if credential is not None:
        return credential
    return _caller_credential.get()


class CallerAuthCache:
    """Bounded TTL cache for positively validated caller credentials.

    Keyed exclusively by ``sha256(f"{scheme}:{token}")`` so raw tokens are never
    stored in memory. Only positive validations (HTTP 200) are cached.
    """

    def __init__(
        self,
        ttl_seconds: float = 60.0,
        maxsize: int = 256,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if maxsize <= 0:
            raise ValueError("maxsize must be positive")
        self._ttl_seconds = float(ttl_seconds)
        self._maxsize = int(maxsize)
        self._clock = clock
        self._entries: OrderedDict[str, float] = OrderedDict()

    def _evict_expired(self, now: float) -> None:
        expired = [key for key, expires_at in self._entries.items() if expires_at <= now]
        for key in expired:
            self._entries.pop(key, None)

    def is_valid(self, token: str, scheme: str) -> bool:
        """Return True if a non-expired positive entry exists for ``(token, scheme)``."""
        now = self._clock()
        key = hash_credential(token, scheme)
        expires_at = self._entries.get(key)
        if expires_at is None:
            return False
        if expires_at <= now:
            self._entries.pop(key, None)
            return False
        self._entries.move_to_end(key)
        return True

    def mark_valid(self, token: str, scheme: str) -> None:
        """Cache a positive validation for ``(token, scheme)``."""
        now = self._clock()
        self._evict_expired(now)
        key = hash_credential(token, scheme)
        self._entries[key] = now + self._ttl_seconds
        self._entries.move_to_end(key)
        while len(self._entries) > self._maxsize:
            self._entries.popitem(last=False)

    def clear(self) -> None:
        """Clear all cached entries."""
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)
