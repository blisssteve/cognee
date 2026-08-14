"""Cognee status dashboard plugin — backend API routes.

Mounted at /api/plugins/cognee-status/ by the dashboard plugin system
(shared between the web dashboard and the Hermes desktop app's backend).

This layer is intentionally thin and read-only: it surfaces the connection
health of the Cognee memory provider by reading the non-secret
``cognee-state.json`` that the Cognee memory plugin (plugins/memory/cognee)
already writes beside its per-profile config — the exact file designed for
external status surfaces. It never probes the Cognee API, never reads
secrets, and performs no writes.

Profile awareness: routes resolve the state file from the ACTIVE Hermes
home (context-local override → HERMES_HOME env → platform default), which
is how the desktop app's per-profile backend children are already scoped.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter

router = APIRouter()

# The state file is small and hot-rewritten by the memory provider; a short
# mtime TTL keeps the chip from showing a stale "connected" hours after the
# provider actually stopped updating it.
_STATE_STALE_AFTER_S = 3600.0


def _resolve_hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        import os

        env_home = os.environ.get("HERMES_HOME")
        return Path(env_home) if env_home else Path.home() / ".hermes"


def _read_state(home: Path) -> Optional[Dict[str, Any]]:
    """Return the parsed cognee-state.json for this home, or None."""
    path = home / "cognee-state.json"
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except Exception:
        # Malformed/partial write — treat as present-but-unreadable.
        return {"_unreadable": True}


def _state_of(connection: Optional[Dict[str, Any]]) -> str:
    if not isinstance(connection, dict):
        return "unknown"
    state = str(connection.get("state", "")).strip().lower()
    return state if state in {"connected", "degraded", "disconnected", "unknown"} else "unknown"


def _status_payload() -> Dict[str, Any]:
    home = _resolve_hermes_home()
    state = _read_state(home)

    payload: Dict[str, Any] = {
        "configured": False,
        "state": "unknown",
        "provider": "cognee",
        "hermes_home": str(home),
    }

    if state is None:
        # No state file: the Cognee memory plugin has never run in this
        # profile (or was fully uninstalled). Not an error — report
        # unconfigured so the chip renders neutral.
        return payload

    payload["configured"] = True

    if state.get("_unreadable"):
        payload["state"] = "unknown"
        payload["detail"] = "state file unreadable"
        return payload

    conn = state.get("connection_status") or {}
    payload["state"] = _state_of(conn)
    checked_at = conn.get("checked_at") or state.get("last_verified_at")
    if checked_at:
        payload["checked_at"] = checked_at
        payload["checked_at_epoch"] = _parse_iso_to_epoch(checked_at)

    # Non-secret routing facts straight from the state file.
    for key in ("mode", "dataset_name", "dataset_id", "platform", "ontology_profile"):
        value = state.get(key)
        if value not in (None, ""):
            payload[key] = value

    node_set = state.get("node_set")
    if isinstance(node_set, list) and node_set:
        payload["node_set"] = node_set

    # Circuit-breaker state is a useful degraded-signal.
    breaker = state.get("circuit_breaker")
    if isinstance(breaker, dict):
        cb_state = breaker.get("state")
        if cb_state in ("open", "half_open"):
            payload["state"] = "degraded"
            payload["circuit_breaker"] = cb_state
        elif cb_state == "closed":
            payload["circuit_breaker"] = "closed"

    # A long-stale state file means the provider hasn't verified recently —
    # surface as degraded so the chip doesn't lie.
    checked_epoch = payload.get("checked_at_epoch")
    if isinstance(checked_epoch, (int, float)) and checked_epoch > 0:
        age = time.time() - float(checked_epoch)
        payload["state_age_s"] = round(age, 1)
        if age > _STATE_STALE_AFTER_S:
            payload["state"] = "degraded"
            payload["stale"] = True

    return payload


def _parse_iso_to_epoch(value: str) -> Optional[float]:
    """Parse an ISO-8601 timestamp to epoch seconds (None on failure)."""
    try:
        from datetime import datetime

        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            from datetime import timezone

            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


@router.get("/status")
async def status() -> Dict[str, Any]:
    """Secret-free Cognee memory provider status for this Hermes home."""
    return _status_payload()
