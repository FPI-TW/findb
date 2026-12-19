"""Bounded, read-only deployment probe. Never poll or acknowledge a scheduler."""

import json
import re
import sys
from datetime import datetime, timezone

import httpx

from findb_fetcher.config import FetcherConfig
from findb_fetcher.source_http import source_http_client


def check(client: httpx.Client, config: FetcherConfig, provider: str) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", provider):
        raise ValueError("invalid provider")
    key = f"full_market_{provider}_v1"
    with client.stream(
        "GET",
        f"{config.source_api_url}/api/v1/source/scheduler-controls/{key}/deployment-readiness",
        headers={"X-API-Key": config.source_client_key, "Accept-Encoding": "identity"},
        timeout=10,
    ) as response:
        if response.status_code != 200 or response.headers.get("cache-control") != "no-store":
            raise ValueError("readiness unavailable")
        raw = bytearray()
        for chunk in response.iter_bytes():
            if len(raw) + len(chunk) > 4096:
                raise ValueError("readiness response too large")
            raw.extend(chunk)
    data = json.loads(raw)
    if (
        not isinstance(data, dict)
        or data.get("provider") != provider
        or data.get("scheduler_key") != key
    ):
        raise ValueError("identity mismatch")
    age = datetime.now(timezone.utc) - datetime.fromisoformat(data["checked_at"])
    if data.get("ready") is not True or not -2 <= age.total_seconds() <= 10:
        raise ValueError("provider not drained")


def main() -> int:
    try:
        config = FetcherConfig.from_env()
        with source_http_client(config) as client:
            check(client, config, sys.argv[1])
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, OSError):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
