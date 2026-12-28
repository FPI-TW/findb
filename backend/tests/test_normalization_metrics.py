"""Contract between the worker, the host sampler and both SSM installations."""

import importlib.util
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import select, text

from app.models.registry import NormalizationJob, NormalizationOutbox
from app.services.normalization_queue import execute_normalization
from tests.script_env import script_env
from tests.test_canonical_ingest_api import _canonical_request, _seed_dataset

ROOT = Path(__file__).resolve().parents[2]


def _module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def sampler():
    return _module(ROOT / "infra/monitoring/normalization_metrics.py")


def _values(metrics):
    return {(m["Dimensions"][1]["Value"], m["MetricName"]): m["Value"] for m in metrics}


@pytest.mark.asyncio
async def test_worker_and_sampler_agree_on_wait_and_deferral(
    sampler, test_engine, test_session, owned_client, source_headers, monkeypatch, caplog
):
    from app.services import normalization_queue

    caplog.set_level("INFO", logger=normalization_queue.__name__)
    await _seed_dataset(test_session)
    response = await owned_client.post(
        "/api/v1/source/ingest", headers=source_headers, json=_canonical_request()
    )
    assert response.status_code == 202
    job = (await test_session.execute(select(NormalizationJob))).scalar_one()
    event = (await test_session.execute(select(NormalizationOutbox))).scalar_one()
    event.status = "published"
    await test_session.commit()
    rows = (await test_session.execute(text(sampler.BACKLOG_SQL))).all()
    counts = next(row for row in rows if row.kind == "other")
    # The owned ingest fixture uses a maintenance owner, even for full_snapshot.
    assert counts.kind == "other" and counts.jobs == 1 and counts.age >= 0

    url = test_engine.url.render_as_string(hide_password=False)
    run_id, original = job.run_id, job.delivery_id
    monkeypatch.setattr(normalization_queue.settings, "NORMALIZATION_LOCK_WAIT_MS", 20)
    async with test_engine.connect() as holder:
        await holder.execute(text("SELECT pg_advisory_xact_lock(hashtext('tw_equity_eod'))"))
        await execute_normalization(run_id, original, database_url=url)
    await test_session.refresh(job)
    assert job.delivery_id != original
    assert job.attempt_count == 0
    await execute_normalization(run_id, original, database_url=url)
    await execute_normalization(run_id, job.delivery_id, database_url=url)
    await execute_normalization(run_id, job.delivery_id, database_url=url)
    await test_session.refresh(job)
    assert job.status == "completed"
    # The test dispatched the replacement directly, bypassing the publisher.
    outbox = (await test_session.execute(text(sampler.BACKLOG_SQL))).one()
    assert outbox.kind == "outbox" and outbox.jobs == 1 and outbox.age >= 0
    messages = [r.getMessage() for r in caplog.records if r.name == normalization_queue.__name__]
    assert any(f"delivery_id={job.delivery_id}" in m and "cleanup_ms=" in m for m in messages)
    monkeypatch.setattr(sampler, "log_lines", lambda *_: messages)
    values = _values(sampler.worker_timings(120))
    assert values["findb-worker", "NormalizationLockDeferrals"] == 1
    assert values["findb-worker", "NormalizationLockP95"] >= 15
    assert values["findb-worker", "NormalizationConnectP95"] >= 0
    assert any("kind=maintenance" in m for m in messages)
    assert values["normalization-other", "NormalizationFirstStarts"] == 1
    assert values["normalization-other", "NormalizationWaitP95"] >= 15


def test_minute_is_closed_retries_excluded_and_dimensions_bounded(sampler, monkeypatch):
    def line(first, wait, kind):
        return (
            f"[INFO] Normalization started: first={first} queue_wait_ms={wait} "
            f"connect_ms=4.5 lock_ms=8.0 kind={kind} run_id=private"
        )

    lines = [line(1, n, "daily") for n in range(1, 21)]
    lines += [line(0, 999, "daily"), line(1, 75, "historical"), line(1, 51, "private")]
    command = Mock(return_value="\n".join(lines))
    monkeypatch.setattr(sampler, "output", command)
    metrics = sampler.worker_timings(120)
    args = command.call_args.args[0]
    assert args[2:6] == ["--since", "60", "--until", "120"]
    assert command.call_args.kwargs["logs"]
    assert {m["Timestamp"] for m in metrics} == {"1970-01-01T00:01:00+00:00"}
    assert "private" not in json.dumps(metrics)
    values = _values(metrics)
    assert values["normalization-daily", "NormalizationWaitP95"] == 19
    assert values["normalization-daily", "NormalizationWaitMax"] == 20
    assert values["normalization-historical", "NormalizationWaitP95"] == 75
    assert values["normalization-other", "NormalizationWaitP95"] == 51
    assert values["findb-worker", "NormalizationLockDeferrals"] == 0
    command.return_value = "old image\n"
    assert sampler.worker_timings(120) == []
    command.return_value = "line\n" * (sampler.LOG_LIMIT + 1)
    with pytest.raises(ValueError):
        sampler.worker_timings(120)


def test_serve_latency_uses_request_path_only(sampler, monkeypatch):
    line = (
        '10.0.0.1 - - [time] "GET /api/v1/serve/query?secret HTTP/1.1" 200 21 '
        '"-" "Mozilla /api/v1/serve/" "-" rt=0.127 urt=0.120 uct=0.001 cf_ray=-'
    )
    monkeypatch.setattr(
        sampler, "log_lines", lambda *_: [line, line.replace("serve/query", "source/query")]
    )
    result = sampler.serve_timings(120)
    assert _values(result) == {
        ("findb-nginx", "ServeRequests"): 1,
        ("findb-nginx", "ServeRequestP95"): 127,
    }
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize(
    "probe,raw",
    [
        ("broker_depth", "[true,2,3]"),
        ("broker_depth", "[-1,0,0]"),
        ("broker_depth", "[]"),
        ("backlog", '{"daily":[1,NaN],"outbox":[0,0]}'),
        ("backlog", '{"unknown":[1,0]}'),
        ("worker_stats", '{"CPUPerc":"NaN%","MemUsage":"1GiB / 8GiB"}'),
        ("worker_stats", '{"CPUPerc":"5%","MemUsage":"--"}'),
    ],
)
def test_invalid_probe_never_becomes_zero(sampler, monkeypatch, probe, raw):
    monkeypatch.setattr(sampler, "output", Mock(return_value=raw))
    with pytest.raises((TypeError, ValueError)):
        getattr(sampler, probe)(120)


def test_four_samples_partial_failure_does_not_hide_others(sampler, monkeypatch, capsys):
    times = iter([120, 120, 120, 135, 135, 150, 150, 165, 165])
    monkeypatch.setattr(sampler, "time", Mock(time=lambda: next(times)))

    def fake(command, **kwargs):
        if command[1] == "stats":
            return '{"CPUPerc":"135.2%","MemUsage":"0.5GiB / 8GiB"}'
        if command[1] == "logs":
            return ""
        if command[2] == "findb-dispatcher":
            return "[5,2,0]"
        raise subprocess.TimeoutExpired("private", 7)

    monkeypatch.setattr(sampler, "output", fake)
    data = sampler.collect()
    for name in ["NormalizationReady", "WorkerCPUPercent"]:
        samples = [m for m in data if m["MetricName"] == name]
        assert len({m["Timestamp"] for m in samples}) == 4
        assert all(m["StorageResolution"] == 1 for m in samples)
    values = _values(data)
    assert values["findb-worker", "WorkerMemoryBytes"] == 512 * 1024**2
    assert values["findb-worker", "WorkerCPUPercent"] == 135.2
    assert values["findb-rabbitmq", "NormalizationUnacked"] == 2
    assert values["findb-rabbitmq", "NormalizationDLQDepth"] == 0
    assert values["host", "NormalizationSamplerSuccess"] == 0
    assert not any(m["MetricName"] == "NormalizationWaiting" for m in data)
    assert capsys.readouterr().err == "normalization probe failed: backlog\n"


def test_empty_backlog_is_distinct_from_probe_failure(sampler, monkeypatch):
    monkeypatch.setattr(sampler, "output", Mock(return_value='{"outbox":[0,0],"daily":[3,3.2]}'))
    values = _values(sampler.backlog(120))
    assert values["normalization-outbox", "NormalizationUnpublished"] == 0
    assert values["normalization-daily", "NormalizationOldestWaitSeconds"] == 3.2
    assert values["normalization-historical", "NormalizationWaiting"] == 0
    assert values["normalization-other", "NormalizationWaiting"] == 0


def test_installation_and_plan_gate(sampler):
    path = "infra/monitoring/normalization_metrics.py"
    policy = _module(ROOT / "infra/deploy/change_policy.py")
    assert policy.classify([path])["infra_plan"]
    for environment in ("production", "staging"):
        tf = (ROOT / "infra/tofu" / environment / "monitoring.tf").read_text()
        assert (
            'each.key == "findb" ? templatefile("${path.module}/../normalization_metrics.sh.tftpl"'
            in tf
        )
        assert f'namespace = "FinDB/{environment.title()}"' in tf
        assert "monitoring/normalization_metrics.py" in tf
        assert "OnUnitActiveSec=5min" in tf
    template = (ROOT / "infra/tofu/normalization_metrics.sh.tftpl").read_text()
    assert "OnCalendar=*-*-* *:*:00 UTC" in template
    assert "systemctl enable --now findb-normalization-metrics.timer" in template
    subprocess.run(["sh", "-n"], input=template, text=True, check=True, env=script_env())
    for probe in (sampler.BROKER_PROBE, sampler.DB_PROBE):
        compile(probe, "<probe>", "exec")
