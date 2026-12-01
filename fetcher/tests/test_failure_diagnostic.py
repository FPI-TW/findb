"""Bounded failure diagnostics shared by Full daily and historical retries."""

import httpx
import pytest

from findb_fetcher.client import SourceAPIResponseError
from findb_fetcher.failure_diagnostic import bounded, failure_diagnostic
from findb_fetcher.full_market_errors import MemberUnavailableError
from findb_fetcher.full_market_state import QuotaBlockedError
from findb_fetcher.provider_adapters.twse import TwseAdapter
from findb_fetcher.providers.tw_official import TwOfficialResponseError


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        # The exchange's own class and status: a block page, a burst limit, a timeout.
        (
            TwOfficialResponseError("x", category="blocked", status_code=403),
            {"category": "blocked", "http_status": 403},
        ),
        (
            TwOfficialResponseError("x", category="rate_limited", status_code=429),
            {"category": "rate_limited", "http_status": 429},
        ),
        (TwOfficialResponseError("x", category="transport"), {"category": "transport"}),
        (MemberUnavailableError("missing_symbol"), {"category": "member:missing_symbol"}),
        (
            QuotaBlockedError("x", quota_wait=True, status_code=429),
            {"category": "quota_blocked", "http_status": 429, "dispatched": False},
        ),
        (httpx.ReadTimeout("x"), {"category": "exception:ReadTimeout"}),
    ],
)
def test_provider_failures_keep_their_class_and_status(exc, expected) -> None:
    assert failure_diagnostic(TwseAdapter(), exc) == expected


def test_an_unclassified_http_failure_keeps_its_status() -> None:
    assert failure_diagnostic(None, SourceAPIResponseError(503)) == {
        "category": "exception:SourceAPIResponseError",
        "http_status": 503,
    }


def test_unbounded_fields_never_survive() -> None:
    assert bounded(
        {
            "category": "Exchange says: slow down",
            "http_status": 4030,
            "provider_code": "E1",
            "dispatched": "yes",
            "message": "free text",
        }
    ) == {"category": "exception:Unknown"}


def test_a_broken_adapter_diagnostic_falls_back_to_the_exception_class() -> None:
    class Broken:
        def diagnostic(self, exc):
            raise KeyError("bug")

    assert failure_diagnostic(Broken(), httpx.ConnectError("x")) == {
        "category": "exception:ConnectError"
    }
