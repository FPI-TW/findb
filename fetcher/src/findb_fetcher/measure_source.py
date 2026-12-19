"""Read-only staging comparison of the public and private Source paths."""

from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from statistics import mean, median

from findb_fetcher.config import ConfigError, FetcherConfig, app_environment
from findb_fetcher.full_market_client import FullMarketProtocolError, FullMarketSourceClient
from findb_fetcher.source_http import SOURCE_HOSTS


def _summary(values: list[float]) -> dict[str, float]:
    # Nearest ranks for exactly 100 measured calls.
    ordered = sorted(values)
    return {
        "mean_ms": mean(values),
        "p50_ms": median(values),
        "p90_ms": ordered[89],
        "p99_ms": ordered[98],
    }


def measure(config: FetcherConfig) -> dict[str, object]:
    origin = "https://" + SOURCE_HOSTS["staging"]
    if app_environment() != "staging" or config.source_api_url not in (origin, origin + ":8443"):
        raise ConfigError("Only the staging Source endpoint can be measured")
    samples: dict[str, list[float]] = {"public": [], "private": []}
    digest = None
    with (
        FullMarketSourceClient(replace(config, source_api_url=origin)) as public,
        FullMarketSourceClient(replace(config, source_api_url=origin + ":8443")) as private,
    ):
        for pair in range(105):
            for name, client in (("public", public), ("private", private)):
                # Keep both connections warm and leave headroom for control polling.
                time.sleep(1)
                start = time.perf_counter()
                snapshot = client.execution_config()
                elapsed = (time.perf_counter() - start) * 1000
                if digest is None:
                    digest = snapshot.get("schedule_digest")
                if (
                    snapshot.get("environment") != "staging"
                    or snapshot.get("provider") != "fmp"
                    or not isinstance(digest, str)
                    or not re.fullmatch("[0-9a-f]{64}", digest)
                    or snapshot.get("schedule_digest") != digest
                ):
                    raise FullMarketProtocolError("Unexpected execution config")
                if pair >= 5:
                    samples[name].append(elapsed)
    stats = {name: _summary(values) for name, values in samples.items()}
    delta = stats["public"]["p50_ms"] - stats["private"]["p50_ms"]
    return {
        "samples_per_route": 100,
        "errors": 0,
        **stats,
        "p50_saved_ms": delta,
        "met_threshold": delta >= 5,
    }


def main() -> int:
    try:
        result = measure(FetcherConfig.from_env())
    except (ConfigError, FullMarketProtocolError, OSError):
        print(json.dumps({"errors": 1, "met_threshold": False, "aborted": True}))
        return 1
    print(json.dumps(result))
    return 0 if result["met_threshold"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
