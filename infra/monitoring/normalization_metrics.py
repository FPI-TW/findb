#!/usr/bin/env python3
"""Sample normalization on the FinDB host without polling the provider runtimes."""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any

# Only the counters leave the container. Reuse the deploy probe's authenticated,
# passive management requests, without launching a RabbitMQ CLI VM every 15s.
BROKER_PROBE = """
import json, os, signal
from scripts.check_queue_health import fetch_dlq_health
signal.alarm(5)
def counts(name):
    return fetch_dlq_health("http://rabbitmq:15672", broker_url=os.environ["CELERY_BROKER_URL"],
                            vhost="/findb", queue_name=name)
main = counts("findb.normalize.v1")
dead = counts("findb.normalize.dlq.v1")
print(json.dumps([main["dlq_ready"], main["dlq_unacked"], dead["dlq_depth"]]))
"""

# Never scan completed history. A run without an owner receipt is not necessarily daily.
BACKLOG_SQL = """
SELECT CASE WHEN w.kind IN ('daily', 'historical') THEN w.kind ELSE 'other' END AS kind,
       count(*) AS jobs,
       greatest(0, extract(epoch FROM now() - min(j.created_at)))::float AS age
FROM normalization_job j
LEFT JOIN provider_work_receipt p ON p.run_id = j.run_id
LEFT JOIN provider_work w ON w.work_id = p.work_id
WHERE j.status IN ('queued', 'retrying')
GROUP BY 1
UNION ALL
SELECT 'outbox', count(*),
       greatest(0, extract(epoch FROM now() - min(created_at)))::float
FROM normalization_outbox
WHERE status IN ('pending', 'publishing')
"""
DB_PROBE = f"""
import asyncio, json, signal
signal.alarm(6)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from app.config import get_settings
from app.db_engine import create_app_engine
async def main():
    engine = create_app_engine(get_settings().DATABASE_URL, application_name="findb-queue-monitor",
                               statement_timeout_seconds=2, pool_size=1, max_overflow=0)
    try:
        async with AsyncSession(engine) as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            await session.execute(text("SET LOCAL lock_timeout='500ms'"))
            rows = await session.execute(text({BACKLOG_SQL!r}))
            print(json.dumps({{kind: [jobs, age] for kind, jobs, age in rows}}))
    finally:
        await engine.dispose()
asyncio.run(main())
"""

Metric = dict[str, Any]
WORKER = "findb-worker"
BROKER = "findb-rabbitmq"
LOG_LIMIT = 10000
START = re.compile(
    r"Normalization started: first=([01]) queue_wait_ms=([0-9.]+) connect_ms=([0-9.]+) "
    r"lock_ms=([0-9.]+) kind=(\w+) "
)
SETTLED = re.compile(
    r"Normalization settled: .*? summary_ms=([0-9]+\.[0-9]+) commit_ms=([0-9]+\.[0-9]+)(?:\s|$)"
)
DEFER = re.compile(
    r"Deferred normalization delivery [0-9a-f-]+ after dataset lock contention "
    r"run_id=[0-9a-f-]+ dataset=\S+ lock_ms=([0-9.]+)$"
)
SERVE = re.compile(
    r'^[^"]+ "[A-Z]+ /api/v1/serve/[^"]*" [0-9]{3} [0-9]+ "[^"]*" "[^"]*" "[^"]*" '
    r"rt=([0-9.]+) urt="
)


def metric(name: str, value: float, unit: str, resource: str, timestamp: int) -> Metric:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid measurement")
    return {
        "MetricName": name,
        "Dimensions": [
            {"Name": "DeploymentUnit", "Value": "findb"},
            {"Name": "Resource", "Value": resource},
        ],
        "Value": value,
        "Unit": unit,
        "Timestamp": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
        "StorageResolution": 1,
    }


def output(command: list[str], *, logs: bool = False, timeout: int = 7) -> str:
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if logs else subprocess.DEVNULL,
        text=True,
        errors="replace",
        timeout=timeout,
        check=True,
    )
    return result.stdout


def worker_stats(at: int) -> list[Metric]:
    raw = output(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", WORKER], timeout=4
    )
    data = json.loads(raw)
    cpu = data["CPUPerc"]
    memory = re.fullmatch(r"([0-9.]+)(B|KiB|MiB|GiB)", data["MemUsage"].split(" / ")[0])
    if not memory or not cpu.endswith("%"):
        raise ValueError
    scale = ("B", "KiB", "MiB", "GiB").index(memory[2])
    return [
        metric("WorkerCPUPercent", float(cpu[:-1]), "Percent", WORKER, at),
        metric(
            "WorkerMemoryBytes", float(memory[1]) * 1024**scale, "Bytes", WORKER, at
        ),
    ]


def broker_depth(at: int) -> list[Metric]:
    raw = output(["docker", "exec", "findb-dispatcher", "python", "-c", BROKER_PROBE])
    ready, unacked, dead = json.loads(raw)
    if not all(type(value) is int for value in (ready, unacked, dead)):
        raise ValueError
    return [
        metric("NormalizationReady", ready, "Count", BROKER, at),
        metric("NormalizationUnacked", unacked, "Count", BROKER, at),
        metric("NormalizationDLQDepth", dead, "Count", BROKER, at),
    ]


def backlog(at: int) -> list[Metric]:
    data = json.loads(
        output(["docker", "exec", "findb-ingest", "python", "-c", DB_PROBE])
    )
    if not isinstance(data, dict) or data.keys() - {
        "daily",
        "historical",
        "other",
        "outbox",
    }:
        raise ValueError
    unpublished, age = data["outbox"]
    if type(unpublished) is not int:
        raise ValueError
    result = [
        metric(
            "NormalizationUnpublished", unpublished, "Count", "normalization-outbox", at
        ),
        metric(
            "NormalizationOldestWaitSeconds", age, "Seconds", "normalization-outbox", at
        ),
    ]
    for kind in ("daily", "historical", "other"):
        count, age = data.get(kind, (0, 0))
        if type(count) is not int:
            raise ValueError
        resource = f"normalization-{kind}"
        result.append(metric("NormalizationWaiting", count, "Count", resource, at))
        result.append(
            metric("NormalizationOldestWaitSeconds", age, "Seconds", resource, at)
        )
    return result


def log_lines(container: str, end: int) -> list[str]:
    # A closed UTC minute. Do not publish a biased percentile from a truncated tail.
    raw = output(
        [
            "docker",
            "logs",
            "--since",
            str(end - 60),
            "--until",
            str(end),
            "--tail",
            str(LOG_LIMIT + 1),
            container,
        ],
        logs=True,
    )
    lines = raw.splitlines()
    if len(lines) > LOG_LIMIT:
        raise ValueError("log window too large")
    return lines


def p95(values: list[float]) -> float:
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def worker_timings(end: int) -> list[Metric]:
    waits: dict[str, list[float]] = {}
    connections, locks = [], []
    summaries, commits = [], []
    deferred = 0
    for line in log_lines(WORKER, end):
        if start := START.search(line):
            if start[1] == "1":
                kind = start[5] if start[5] in ("daily", "historical") else "other"
                waits.setdefault(kind, []).append(float(start[2]))
            connections.append(float(start[3]))
            locks.append(float(start[4]))
        elif delay := DEFER.search(line):
            deferred += 1
            locks.append(float(delay[1]))
        elif settled := SETTLED.search(line):
            summaries.append(float(settled[1]))
            commits.append(float(settled[2]))
    # A previous image, an idle worker and a log gap are not zero-latency samples.
    at = end - 60
    result: list[Metric] = []
    if locks:
        result.extend(
            [
                metric("NormalizationLockDeferrals", deferred, "Count", WORKER, at),
                metric("NormalizationLockP95", p95(locks), "Milliseconds", WORKER, at),
            ]
        )
    # Settlements can fall in a later minute than their starts.
    if summaries:
        result.append(
            metric("NormalizationSettlements", len(summaries), "Count", WORKER, at)
        )
        for stage, values in (("Summary", summaries), ("Commit", commits)):
            prefix = f"Normalization{stage}"
            result.append(
                metric(prefix + "P95", p95(values), "Milliseconds", WORKER, at)
            )
            result.append(
                metric(prefix + "Max", max(values), "Milliseconds", WORKER, at)
            )
    if connections:
        result.append(
            metric(
                "NormalizationConnectP95", p95(connections), "Milliseconds", WORKER, at
            )
        )
    for kind, samples in waits.items():
        resource = f"normalization-{kind}"
        result.extend(
            [
                metric("NormalizationFirstStarts", len(samples), "Count", resource, at),
                metric(
                    "NormalizationWaitP95", p95(samples), "Milliseconds", resource, at
                ),
                metric(
                    "NormalizationWaitMax", max(samples), "Milliseconds", resource, at
                ),
            ]
        )
    return result


def serve_timings(end: int) -> list[Metric]:
    elapsed = [
        float(match[1]) * 1000
        for line in log_lines("findb-nginx", end)
        if (match := SERVE.search(line))
    ]
    if not elapsed:
        return []
    return [
        metric(
            "ServeRequestP95", p95(elapsed), "Milliseconds", "findb-nginx", end - 60
        ),
        metric("ServeRequests", len(elapsed), "Count", "findb-nginx", end - 60),
    ]


def collect() -> list[Metric]:
    metrics: list[Metric] = []
    failures = 0
    minute = int(time.time()) // 60 * 60
    for slot in range(4):
        target = minute + 15 * slot
        time.sleep(max(0, target - time.time()))
        at = int(time.time())
        if at >= target + 15:
            failures += 1
            continue
        probes = [(worker_stats, at), (broker_depth, at)]
        # Spread the slower probes over the first three samples of the minute.
        if slot == 0:
            probes.append((backlog, at))
        elif slot == 1:
            probes.append((worker_timings, minute))
        elif slot == 2:
            probes.append((serve_timings, minute))
        for probe, stamp in probes:
            try:
                metrics.extend(probe(stamp))
            except (
                OSError,
                subprocess.SubprocessError,
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
                OverflowError,
            ):
                # Never log a subprocess exception: commands, stderr and logs can be sensitive.
                print(f"normalization probe failed: {probe.__name__}", file=sys.stderr)
                failures += 1
    metrics.append(
        metric(
            "NormalizationSamplerSuccess", int(not failures), "Count", "host", minute
        )
    )
    return metrics


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", required=True)
    parser.add_argument(
        "--namespace", required=True, choices=("FinDB/Staging", "FinDB/Production")
    )
    args = parser.parse_args()
    metrics = collect()
    try:
        output(
            [
                "aws",
                "cloudwatch",
                "put-metric-data",
                "--region",
                args.region,
                "--namespace",
                args.namespace,
                "--metric-data",
                json.dumps(metrics, allow_nan=False),
            ],
            timeout=8,
        )
    except (OSError, subprocess.SubprocessError):
        print("normalization metrics publish failed", file=sys.stderr)
        return 1
    return int(not metrics[-1]["Value"])


if __name__ == "__main__":
    raise SystemExit(main())
