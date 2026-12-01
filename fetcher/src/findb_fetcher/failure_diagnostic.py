"""Bounded failure classes shared by Full daily and historical retries.

A diagnostic names what failed (a class, an HTTP status, a provider code, whether the
provider call may have run) and never carries provider free text or response bodies.
"""

from __future__ import annotations

import re
from typing import Any

from findb_fetcher.full_market_errors import MemberUnavailableError
from findb_fetcher.full_market_state import DIAGNOSTIC_CATEGORY, QuotaBlockedError

# Why a historical date was retried later instead of finishing in this attempt.
DEFERRAL_REASON = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def exception_category(exc: BaseException) -> str:
    name = re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__).lstrip("_0123456789")
    return "exception:" + (name[:60] or "Unknown")


def failure_diagnostic(adapter: Any, exc: BaseException) -> dict[str, Any]:
    """The provider failure's bounded fields: the adapter's own class first."""
    diagnose = getattr(adapter, "diagnostic", None)
    try:
        fields = diagnose(exc) if callable(diagnose) else None
    except Exception:
        # Describing a failure must never replace the failure's own retry decision.
        fields = None
    if fields is None:
        if isinstance(exc, MemberUnavailableError):
            fields = {"category": f"member:{exc.code}"}
        elif isinstance(exc, QuotaBlockedError):
            fields = {
                "category": "quota_blocked",
                "http_status": exc.status_code,
                "dispatched": exc.dispatched,
            }
        else:
            # An unclassified HTTP-shaped failure still keeps its status.
            fields = {
                "category": exception_category(exc),
                "http_status": getattr(exc, "status_code", None),
            }
    return bounded(fields)


def bounded(fields: dict[str, Any]) -> dict[str, Any]:
    """Keep only well-formed fields; an invalid class falls back to an unknown one."""
    category = fields.get("category")
    out: dict[str, Any] = {
        "category": category
        if isinstance(category, str) and DIAGNOSTIC_CATEGORY.fullmatch(category)
        else "exception:Unknown"
    }
    for name in ("http_status", "provider_code"):
        code = fields.get(name)
        if type(code) is int and 0 <= code <= 999:
            out[name] = code
    if isinstance(fields.get("dispatched"), bool):
        out["dispatched"] = fields["dispatched"]
    return out
