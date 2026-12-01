"""A historical retry's deferral proof is a bounded class, never provider free text."""

import pytest

from app.services.provider_work import valid_deferral


@pytest.mark.parametrize(
    "deferral",
    [
        {"reason": "deferred"},
        {"reason": "provider_retry", "category": "blocked", "http_status": 403},
        {"reason": "provider_retry", "category": "exception:ReadTimeout"},
        {
            "reason": "provider_quota_wait",
            "category": "rate_limited",
            "http_status": 429,
            "provider_code": 429,
            "dispatched": True,
        },
    ],
)
def test_bounded_deferrals_are_accepted(deferral):
    assert valid_deferral("retry", deferral)


@pytest.mark.parametrize(
    ("outcome", "deferral"),
    [
        ("completed", {"reason": "provider_retry"}),
        ("retry", "provider_retry"),
        ("retry", {}),
        ("retry", {"reason": "Provider Retry"}),
        ("retry", {"reason": "provider_retry", "category": "blocked page"}),
        ("retry", {"reason": "provider_retry", "http_status": 4030}),
        ("retry", {"reason": "provider_retry", "http_status": "403"}),
        ("retry", {"reason": "provider_retry", "http_status": True}),
        ("retry", {"reason": "provider_retry", "dispatched": "yes"}),
        ("retry", {"reason": "provider_retry", "message": "free text"}),
    ],
)
def test_unbounded_or_misplaced_deferrals_are_refused(outcome, deferral):
    assert not valid_deferral(outcome, deferral)
