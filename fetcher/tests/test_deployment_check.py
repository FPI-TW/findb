from datetime import datetime, timedelta, timezone

import httpx
import pytest

from findb_fetcher.config import FetcherConfig
from findb_fetcher.deployment_check import check


@pytest.mark.parametrize(
    "fault", ["", "provider", "key", "cache", "stale", "busy", "invalid", "missing"]
)
def test_readiness_is_a_read_only_exact_probe(fault):
    config = FetcherConfig("https://source.example", "test-key")

    def handler(request):
        assert (
            request.method == "GET"
            and request.url.path
            == "/api/v1/source/scheduler-controls/full_market_finlab_v1/deployment-readiness"
        )
        assert request.headers["X-API-Key"] == "test-key"
        now = datetime.now(timezone.utc) - timedelta(seconds=60 if fault == "stale" else 0)
        return httpx.Response(
            404 if fault == "missing" else 200,
            headers={} if fault == "cache" else {"Cache-Control": "no-store"},
            json={
                "provider": "other" if fault == "provider" else "finlab",
                "scheduler_key": "other" if fault == "key" else "full_market_finlab_v1",
                "ready": 1 if fault == "invalid" else fault != "busy",
                "checked_at": now.isoformat(),
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        if not fault:
            check(client, config, "finlab")
        else:
            with pytest.raises(ValueError):
                check(client, config, "finlab")
