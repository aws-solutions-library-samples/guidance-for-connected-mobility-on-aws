"""Cancel unused fault-grounding bookings via DMS D9a (spec 2026-11-02 D9b).

``cancel_unused`` calls POST /api/dms/fleet/repair-orders/cancel-fault-bookings with
the operator's own ID token, no redirects, https only, timeout ≤ 8 s.

Returns one of:
  {"status": "done",    "cancelled": [...], "kept": [...]}   — DMS 200, all entries notified
  {"status": "partial", "cancelled": [...], "kept": [...]}   — DMS 200, some entries not notified
  {"status": "failed",  "error": "not_configured"}           — endpoint absent or not https
  {"status": "failed",  "error": "dms_unreachable"}          — network / timeout failure
  {"status": "failed",  "error": "dms_refused"}              — non-200 HTTP status
  {"status": "failed",  "error": "dms_bad_answer"}           — 200 but unexpected body shape

Never raises.  ``partial`` means the retry route (POST .../override-bookings) can re-call.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_CANCEL_PATH = "/api/dms/fleet/repair-orders/cancel-fault-bookings"
_MAX_RESPONSE_BYTES = 64 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the Authorization header must not leave the configured host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())
_open = _OPENER.open


def cancel_unused(
    vin: str,
    codes: list[str],
    reason: str,
    token: str,
    endpoint: str,
    timeout_s: float,
    opener: Any = _open,
) -> dict[str, Any]:
    """Cancel fault-grounding ROs that haven't started yet for ``vin``/``codes``.

    Calls DMS D9a POST .../cancel-fault-bookings with the caller's own token.
    ``endpoint`` must be an https:// URL or ``not_configured`` is returned.

    ``status`` is ``"done"`` only when every cancelled entry has ``notified=True``,
    else ``"partial"`` (one-or-more unnotified; the retry route re-calls).
    """
    endpoint = (endpoint or "").strip()
    if not endpoint.startswith("https://"):
        return {"status": "failed", "error": "not_configured"}

    url = endpoint.rstrip("/") + _CANCEL_PATH
    body_data = json.dumps({
        "vehicle_vin": vin,
        "fault_codes": codes,
        "reason": reason,
    }).encode()
    try:
        req = urllib.request.Request(
            url,
            data=body_data,
            method="POST",
            headers={
                "Authorization": token,
                "Content-Type": "application/json",
            },
        )
        with opener(req, timeout=timeout_s) as response:
            status = response.status
            raw = response.read(_MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read(_MAX_RESPONSE_BYTES)
        except Exception:  # noqa: BLE001
            raw = b""
    except Exception:  # noqa: BLE001 — timeout, DNS, TLS, connection refused
        return {"status": "failed", "error": "dms_unreachable"}

    if status != 200:
        return {"status": "failed", "error": "dms_refused"}

    try:
        parsed = json.loads(raw) if raw else None
    except (ValueError, RecursionError):  # RecursionError is not a ValueError (Python 3.12+)
        return {"status": "failed", "error": "dms_bad_answer"}

    if not isinstance(parsed, dict):
        return {"status": "failed", "error": "dms_bad_answer"}
    cancelled = parsed.get("cancelled")
    kept = parsed.get("kept")
    if not isinstance(cancelled, list) or not isinstance(kept, list):
        return {"status": "failed", "error": "dms_bad_answer"}

    # "done" only when every cancelled entry is notified; else "partial"
    all_notified = all(
        isinstance(c, dict) and c.get("notified") is True
        for c in cancelled
    ) if cancelled else True

    return {
        "status": "done" if all_notified else "partial",
        "cancelled": cancelled,
        "kept": kept,
    }
