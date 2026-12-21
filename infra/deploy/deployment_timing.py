#!/usr/bin/env python3
"""Report deployment wall time without adding parallel jobs or hiding host checks."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit


def timestamp(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def union(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if result and start <= result[-1][1]:
            result[-1] = result[-1][0], max(result[-1][1], end)
        else:
            result.append((start, end))
    return result


def duration(intervals: list[tuple[float, float]]) -> float:
    return sum(end - start for start, end in union(intervals))


def subtract(
    intervals: list[tuple[float, float]], occupied: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    result = union(intervals)
    for left, right in union(occupied):
        pieces = []
        for start, end in result:
            if right <= start or left >= end:
                pieces.append((start, end))
            else:
                if start < left:
                    pieces.append((start, left))
                if end > right:
                    pieces.append((right, end))
        result = pieces
    return result


def report(jobs: list[dict], created_at: str | None = None) -> dict:
    selected = [
        j
        for j in jobs
        if j.get("conclusion") != "skipped"
        and j.get("completed_at")
        and j["name"] not in ("deployment-summary",)
        and not j["name"].startswith("report-")
    ]
    if not selected:
        return {"status": "no_samples"}
    work, verify, waiting, stages = [], [], [], []
    for job in selected:
        span = timestamp(job["started_at"]), timestamp(job["completed_at"])
        if job["name"].startswith("verify /"):
            verify.append(span)
            continue
        waits = [
            (timestamp(s["started_at"]), timestamp(s["completed_at"]))
            for s in job.get("steps", [])
            if s["name"] == "Wait for same-revision FinDB staging rollout"
            and s.get("conclusion") != "skipped"
            and s.get("completed_at")
        ]
        waiting.extend(waits)
        work.extend(subtract([span], waits))
        phases = [
            {
                "name": step["name"],
                "started_at": step["started_at"],
                "completed_at": step["completed_at"],
                "seconds": timestamp(step["completed_at"]) - timestamp(step["started_at"]),
            }
            for step in job.get("steps", [])
            if step.get("started_at")
            and step.get("completed_at")
            and step.get("conclusion") != "skipped"
        ]
        stages.append(
            {
                "name": job["name"],
                "started_at": job["started_at"],
                "completed_at": job["completed_at"],
                "seconds": span[1] - span[0],
                "steps": phases,
            }
        )
    has_rollout = any(" / deploy" in j["name"] for j in selected)
    first = min(timestamp(j["started_at"]) for j in selected)
    total = max(timestamp(j["completed_at"]) for j in selected) - first
    queue = max(0, first - timestamp(created_at)) if created_at else None
    verify_only = subtract(verify, work)
    wait_only = subtract(waiting, work + verify_only)
    net = total - duration(verify_only) - duration(wait_only)
    return {
        "status": ("success" if has_rollout else "skipped")
        if all(j.get("conclusion") == "success" for j in selected)
        else "failed",
        "wall_seconds": total,
        "queue_seconds": queue,
        "trigger_to_completion_seconds": total + queue if queue is not None else None,
        "verify_seconds": duration(verify_only),
        "dependency_wait_seconds": duration(wait_only),
        "deployment_seconds": net,
        "under_300_seconds": has_rollout
        and net < 300
        and all(j.get("conclusion") == "success" for j in selected),
        "stages": stages,
    }


def availability(samples: list[tuple[str, int, bool]]) -> dict:
    # A missing baseline or recovery is an open interval, never zero downtime.
    windows = []
    last_success = None
    for at, status, healthy in samples:
        if healthy:
            last_success = at
            if windows and windows[-1]["recovered"] is None:
                windows[-1]["recovered"] = at
        elif not windows or windows[-1]["recovered"] is not None:
            windows.append(
                {
                    "last_success": last_success,
                    "first_failure": at,
                    "status": status,
                    "recovered": None,
                }
            )
    return {"sample_count": len(samples), "last_success": last_success, "windows": windows}


def lookup_sample(host: str) -> tuple[list[int], bool]:
    """Allow a single same-origin query redirect within the original time budget."""
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
        raise ValueError("invalid deployment host")
    path = "/dashboard/lookup"
    url = f"https://{host}{path}"
    deadline = time.monotonic() + 3
    chain = []
    for hop in range(2):
        remaining = deadline - time.monotonic()
        if remaining < 0.001:
            return [*chain, 0], False
        try:
            response = subprocess.run(
                [
                    "curl",
                    "-q",
                    "-s",
                    "--globoff",
                    "--max-time",
                    f"{remaining:.3f}",
                    "--max-filesize",
                    "1048576",
                    "-w",
                    r"\n%{http_code}\n%{content_type}\n%{redirect_url}",
                    "-H",
                    "Cache-Control: no-cache",
                    url,
                ],
                capture_output=True,
                timeout=remaining + 0.25,
                check=True,
            )
            body, code, content_type, redirect = response.stdout.rsplit(b"\n", 3)
            status = int(code)
            chain.append(status)
            if status == 200:
                html = content_type.partition(b";")[0].strip().lower() == b"text/html"
                return chain, html and re.search(
                    rb"<h1\b[^>]*>\s*" + "金融商品查詢".encode() + rb"\s*</h1>", body
                ) is not None
            if hop or status != 307:
                break
            # curl resolves relative Location values but never follows them itself.
            target = urlsplit(redirect.decode("ascii"))
            if (
                target.scheme != "https"
                or target.netloc.lower() != host.lower()
                or target.path != path
                or not target.query
                or target.fragment
            ):
                break
            url += "?" + target.query
        except (ValueError, OSError, subprocess.SubprocessError):
            return [*chain, 0], False
    return chain, False


def probe(host: str) -> None:
    """Observe public availability independently of the SSM health gate."""
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    samples = []
    for _ in range(260):
        started = time.monotonic()
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        chain, healthy = lookup_sample(host)
        samples.append((at, chain[-1], healthy))
        print(
            f"deployment_probe at={at} status={chain[-1]} "
            f"http_chain={','.join(map(str, chain))} healthy={int(healthy)}",
            flush=True,
        )
        if stop.wait(max(0, 5 - (time.monotonic() - started))):
            break
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
        output.write(
            "### Dashboard 公開入口取樣（目標間隔 5 秒，狀態 0 表示請求失敗，200 仍須通過頁面驗證）\n\n"
        )
        output.write("```json\n" + json.dumps(availability(samples), indent=2) + "\n```\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe-host")
    parser.add_argument("--repository")
    parser.add_argument("--run-id")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.probe_host:
        probe(args.probe_host)
        return
    if not (args.repository and args.run_id and args.output):
        parser.error("missing report arguments")
    base = f"repos/{args.repository}/actions/runs/{args.run_id}"
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    raw = subprocess.check_output(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"{base}/attempts/{attempt}/jobs?per_page=100",
        ],
        text=True,
    )
    created_at = None
    # Run creation belongs to the first attempt only. Do not charge time
    # between retries to the runner queue.
    if attempt == "1":
        try:
            created_at = json.loads(
                subprocess.check_output(["gh", "api", base], text=True, timeout=15)
            )["created_at"]
            timestamp(created_at)
        except (
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
            OSError,
            subprocess.SubprocessError,
        ):
            created_at = None
    result = report([job for page in json.loads(raw) for job in page["jobs"]], created_at)
    result["attempt"] = attempt
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    lines = ["### 部署耗時", "", "| 項目 | 秒 |", "| --- | ---: |"]
    for key, label in (
        ("trigger_to_completion_seconds", "觸發至部署完成"),
        ("queue_seconds", "首次排隊"),
        ("wall_seconds", "總牆鐘"),
        ("verify_seconds", "僅 verify/test 阻塞"),
        ("dependency_wait_seconds", "僅跨單元等待"),
        ("deployment_seconds", "部署淨耗時"),
    ):
        if result.get(key) is not None:
            lines.append(f"| {label} | {result[key]:.0f} |")
    lines += [
        "",
        f"執行結果：{result['status']}。五分鐘為增量部署驗收目標，冷建置與 migration 需另行分類；失敗樣本不視為達標。",
        "",
    ]
    lines += ["| Job／階段（並行時間不累加） | 秒 |", "| --- | ---: |"]
    for stage in result.get("stages", []):
        lines.append(f"| {stage['name']} | {stage['seconds']:.0f} |")
        for phase in stage["steps"]:
            lines.append(f"| {stage['name']} / {phase['name']} | {phase['seconds']:.0f} |")
    lines.append("")
    if result.get("deployment_seconds", 0) >= 300:
        print("::warning title=部署超過五分鐘::請查看部署耗時與各階段紀錄。")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
        output.write("\n".join(lines))


if __name__ == "__main__":
    main()
