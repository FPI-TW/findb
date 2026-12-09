"""Daily publication is complete, per-round and independent of prepared recovery."""

from copy import deepcopy
from datetime import datetime

import httpx
import pytest

from execution_config_support import publication, signed
from findb_fetcher.config import FetcherConfig
from findb_fetcher.execution_config import resolve_execution_config
from findb_fetcher.full_market_client import FullMarketProtocolError, FullMarketSourceClient
from test_full_market import _runtime

FINLAB_FEEDS = {
    "tw_equity_eod",
    "tw_etf_eod",
    "tw_equity_bar_1m",
    "tw_etf_bar_1m",
    "tw_equity_tick",
    "tw_etf_tick",
    "tw_market_panel_early",
    "tw_market_panel_late",
}
# FinLab's daily EOD and panel tables run in the default lane, its intraday feeds in their own.
DEFAULT_LANE = {"tw_equity_eod", "tw_etf_eod", "tw_market_panel_early", "tw_market_panel_late"}
LANE_FEEDS = {"default": DEFAULT_LANE, "intraday": FINLAB_FEEDS - DEFAULT_LANE}


def resolve(value, lane="default"):
    return resolve_execution_config(
        value, provider="finlab", environment="local", profile="full_market", lane=lane
    )


def _lane_feed(value, lane="default"):
    return next(feed for feed in value["feeds"] if feed["dataset_key"] in LANE_FEEDS[lane])


# A missing installed feed or an uninstalled published one is catalog skew, not a
# fault: see the older/newer Backend tests below.
@pytest.mark.parametrize(
    "fault",
    [
        "version",
        "environment",
        "profile",
        "provider",
        "extra",
        "empty",
        "duplicate",
        "contract",
        "timezone",
        "clock",
        "lag",
        "window",
        "deadline",
        "monitor",
        "slot",
        "digest",
    ],
)
@pytest.mark.parametrize("lane", ["default", "intraday"])
def test_invalid_complete_snapshot_fails_closed(fault, lane):
    value = publication("finlab", profile="full_market", environment="local")
    # Each lane's consumer validates the feeds it runs.
    feed = _lane_feed(value, lane)
    if fault == "version":
        value["schema_version"] = 2
    elif fault in {"environment", "provider"}:
        value[fault] = "unknown"
    elif fault == "profile":
        value["execution_profile"] = "pilot"  # Retired profile fails closed.
    elif fault == "extra":
        value["extra"] = True
    elif fault == "empty":
        value["feeds"] = []
    elif fault == "duplicate":
        value["feeds"].append(deepcopy(feed))
    elif fault == "contract":
        feed["contract"]["current_version"] = 999
    elif fault == "timezone":
        feed["source_timezone"] = "Not/AZone"
    elif fault == "clock":
        feed["scheduled_time"] = "25:00"
    elif fault == "lag":
        feed["target_date_lag_days"] = True
    elif fault == "window":
        feed["publication_retry_window_seconds"] = 0
    elif fault == "deadline":
        feed["completion_deadline"]["local_time"] = "invalid"
    elif fault == "monitor":
        feed["bounded_monitor"] = {"enabled": True, "deadline": None}
    elif fault == "slot":
        feed["slot_id"] = "taiwan_market_window"
    signed(value)
    if fault == "digest":
        value["schedule_digest"] = "0" * 64
    with pytest.raises((ValueError, KeyError)):
        resolve(value, lane)


def test_a_lane_never_validates_or_plans_another_lanes_feeds():
    value = publication("finlab", profile="full_market", environment="local")
    _lane_feed(value, "intraday")["source_timezone"] = "Not/AZone"
    signed(value)
    assert {feed["dataset_key"] for feed in resolve(value).feeds} == LANE_FEEDS["default"]
    with pytest.raises((ValueError, KeyError)):
        resolve(value, "intraday")


@pytest.mark.parametrize("fault", [None, "timezone", "digest"])
def test_an_older_backend_publishes_fewer_feeds_but_never_unvalidated_ones(fault):
    # Backend not yet deployed with a feed this image installs (or a narrower
    # maintenance credential): the published feeds run, the missing one waits.
    value = publication("finlab", profile="full_market", environment="local")
    value["feeds"] = [feed for feed in value["feeds"] if feed["dataset_key"] != "tw_etf_eod"]
    if fault == "timezone":
        _lane_feed(value)["source_timezone"] = "Not/AZone"
    signed(value)
    if fault == "digest":
        value["schedule_digest"] = "0" * 64
    if fault is None:
        snapshot = resolve(value)
        assert [feed["dataset_key"] for feed in snapshot.feeds] == [
            feed["dataset_key"]
            for feed in value["feeds"]
            if feed["dataset_key"] in LANE_FEEDS["default"]
        ]
        assert len(snapshot.feeds) == len(LANE_FEEDS["default"]) - 1
    else:
        with pytest.raises((ValueError, KeyError)):
            resolve(value)


def test_a_newer_backends_feed_is_skipped_without_stopping_the_installed_ones():
    # Backend deployed first with a feed this image does not install yet (#715).
    value = publication("finlab", profile="full_market", environment="local")
    newer = {
        **deepcopy(value["feeds"][0]),
        "dataset_key": "tw_newer_eod",
        # A newer Backend may also publish fields this image does not know.
        "future_field": True,
    }
    value["feeds"].append(newer)
    snapshot = resolve(signed(value))
    assert "tw_newer_eod" not in {feed["dataset_key"] for feed in snapshot.feeds}
    assert len(snapshot.feeds) == len(LANE_FEEDS["default"])

    # The snapshot is still validated as a whole: duplicates, another provider's
    # feed or a scope with nothing this image installs never pass.
    duplicate = publication("finlab", profile="full_market", environment="local")
    duplicate["feeds"].append(deepcopy(duplicate["feeds"][0]))
    foreign = publication("finlab", profile="full_market", environment="local")
    foreign["feeds"].append({**deepcopy(newer), "provider": "twelve_data"})
    only_newer = publication("finlab", profile="full_market", environment="local")
    only_newer["feeds"] = [newer]
    for bad in (duplicate, foreign, only_newer):
        with pytest.raises(ValueError):
            resolve(signed(bad))


def test_a_version_source_also_accepts_never_stops_an_installed_feed():
    # Source starts accepting the intraday month version (#731) before or after this
    # image: the Fetcher delivers the current version either way.
    value = publication("finlab")
    for feed in value["feeds"]:
        if feed["contract"]["schema_id"] == "intraday_partition":
            feed["contract"]["accepted_versions"] = [1, 2]
    snapshot = resolve(signed(value), lane="intraday")
    assert {feed["dataset_key"] for feed in snapshot.feeds} == LANE_FEEDS["intraday"]
    # A different current version is still another contract.
    changed = publication("finlab")
    _lane_feed(changed, "intraday")["contract"]["current_version"] = 2
    with pytest.raises(ValueError, match="contract"):
        resolve(signed(changed), lane="intraday")


def test_snapshot_is_detached_and_has_complete_authorized_scopes():
    value = publication("finlab", profile="full_market", environment="local")
    snapshots = {lane: resolve(value, lane) for lane in LANE_FEEDS}
    for feed in value["feeds"]:
        feed["scheduled_time"] = "00:00"
    for lane, snapshot in snapshots.items():
        assert snapshot.feeds[0]["scheduled_time"] != "00:00"
        # Each lane sees its own feeds; together they are the whole authorized scope.
        assert {f["dataset_key"] for f in snapshot.feeds} == LANE_FEEDS[lane]
    assert all("slot_id" not in feed for feed in value["feeds"])


def test_round_replaces_snapshot_and_failure_never_reuses_previous(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENVIRONMENT", "local")
    runtime, source, _ = _runtime(tmp_path)
    body = publication(scheduled_time="17:00")
    source.execution_config = lambda: body
    observations = []

    def queued(*, snapshot):
        observations.append(snapshot)
        # Backend publishes during the round: its result was already copied.
        body["feeds"][0]["scheduled_time"] = "18:00"
        signed(body)
        assert snapshot.feeds[0]["scheduled_time"] == (
            "17:00" if len(observations) == 1 else "18:00"
        )
        return {}

    runtime._queued_cycle = queued
    runtime.cycle()
    runtime.cycle()
    assert observations[0].digest != observations[1].digest

    def unavailable():
        raise FullMarketProtocolError("unavailable")

    source.execution_config = unavailable
    with pytest.raises(FullMarketProtocolError):
        runtime.cycle()
    assert runtime.schedule_snapshot is None and len(observations) == 2
    runtime.close()


def test_drain_does_not_request_schedule_or_enqueue_new_dates(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from findb_fetcher import provider_work

    runtime, source, _ = _runtime(tmp_path)
    source.execution_config = lambda: pytest.fail("prepared recovery requested daily schedule")
    runtime._ensure_proof = lambda: None
    source.request = lambda method, path: {
        "acquisition_allowed": True,
        "admitted_dataset_keys": ["us_equity_eod"],
    }
    runtime._enqueue = lambda *args: pytest.fail("drain enqueued a new date or maintenance")
    source.universes = lambda *args: pytest.fail("drain planned a date")

    @contextmanager
    def claim(*args, **kwargs):
        yield None

    monkeypatch.setattr(provider_work, "claimed_work", claim)
    runtime.drain()
    runtime.close()


@pytest.mark.parametrize(
    "instant,clock,expected",
    [
        ("2026-03-06T21:59:00+00:00", "17:00", "2026-03-05"),
        ("2026-03-06T22:00:00+00:00", "17:00", "2026-03-06"),
        ("2026-03-09T20:59:00+00:00", "17:00", "2026-03-08"),
        ("2026-03-09T21:00:00+00:00", "17:00", "2026-03-09"),
        ("2026-11-02T22:00:00+00:00", "17:00", "2026-11-02"),
        ("2027-01-01T00:00:00+00:00", "20:00", "2026-12-30"),
    ],
)
def test_published_clock_controls_due_dates_across_dst_and_year(
    tmp_path, monkeypatch, instant, clock, expected
):
    from contextlib import contextmanager

    import findb_fetcher.full_market_runtime as module
    from findb_fetcher import provider_work

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(instant).astimezone(tz)

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setenv("APP_ENVIRONMENT", "local")
    runtime, source, _ = _runtime(tmp_path)
    source.execution_config = lambda: publication(scheduled_time=clock)
    runtime._ensure_proof = lambda: None
    source.request = lambda *args: {
        "acquisition_allowed": True,
        "admitted_dataset_keys": ["us_equity_eod"],
    }
    source.universes = lambda *args: {
        "activation": {"enabled": True, "activation_date": expected},
        "published_release_id": "frozen",
    }
    enqueued = []
    runtime._enqueue = enqueued.append

    @contextmanager
    def claim(*args, **kwargs):
        yield None

    monkeypatch.setattr(provider_work, "claimed_work", claim)
    runtime.cycle()
    daily = [r for r in enqueued if r["kind"] == "daily"]
    assert [row["trade_date"] for row in daily] == [expected]
    assert daily[0]["scope"]["feed"]["scheduled_time"] == clock
    runtime.close()


@pytest.mark.parametrize("lane", ["default", "intraday"])
def test_a_date_queues_its_earlier_scheduled_feeds_first(tmp_path, monkeypatch, lane):
    from contextlib import contextmanager

    import findb_fetcher.full_market_runtime as module
    from findb_fetcher import provider_work

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # 19:00 in Taipei: the day's bars and intraday feeds are due in the same round;
            # the panel tables (20:00 and 22:00) are due only for the day before.
            return datetime.fromisoformat("2026-11-13T11:00:00+00:00").astimezone(tz)

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setenv("APP_ENVIRONMENT", "local")
    runtime, source, _ = _runtime(tmp_path, provider="finlab", lane=lane)
    source.execution_config = lambda: publication("finlab")
    runtime._ensure_proof = lambda: None
    source.request = lambda *args: {
        "acquisition_allowed": True,
        "admitted_dataset_keys": sorted(FINLAB_FEEDS),
    }
    source.universes = lambda *args: {
        "activation": {"enabled": True, "activation_date": "2026-11-12"},
        "published_release_id": "frozen",
    }
    enqueued = []
    runtime._enqueue = enqueued.append

    @contextmanager
    def claim(*args, **kwargs):
        yield None

    monkeypatch.setattr(provider_work, "claimed_work", claim)
    runtime.cycle()
    runtime.close()

    daily = [(r["trade_date"], r["dataset_key"]) for r in enqueued if r["kind"] == "daily"]
    # Each lane queues only its own feeds, a date's earlier scheduled ones first: the
    # daily bars no longer share a FIFO with the hours of intraday work.
    one_date = {
        "default": ["tw_equity_eod", "tw_etf_eod"],
        "intraday": ["tw_equity_bar_1m", "tw_equity_tick", "tw_etf_bar_1m", "tw_etf_tick"],
    }[lane]
    # Each feed keeps its own clock: a panel dataset is queued once its own time has come.
    panels = ["tw_market_panel_early", "tw_market_panel_late"] if lane == "default" else []
    assert daily == [
        *(("2026-11-12", key) for key in (*one_date, *panels)),
        *(("2026-11-13", key) for key in one_date),
    ]


@pytest.mark.parametrize("fault", [None, "http", "cache", "bytes", "object"])
def test_source_publication_is_bounded_authenticated_and_never_cached(monkeypatch, fault):
    import findb_fetcher.full_market_client as module

    monkeypatch.setattr(module, "source_permit", lambda *args: None)
    requests = []

    def response(request):
        requests.append(request)
        assert request.url.path == "/api/v1/source/execution-config"
        assert dict(request.url.params) == {
            "execution_profile": "full_market",
            "schema_version": "1",
        }
        assert request.headers["X-API-Key"] == "secret"
        if fault == "http":
            return httpx.Response(503, headers={"Retry-After": "12"})
        return httpx.Response(
            200,
            headers={"Cache-Control": "public" if fault == "cache" else "no-store"},
            content=b" " * 65537 if fault == "bytes" else None,
            json=[] if fault == "object" else publication(profile="full_market"),
        )

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        source = FullMarketSourceClient(
            FetcherConfig(source_api_url="https://source.example", source_client_key="secret"),
            client=client,
            execution_profile="full_market",
        )
        if fault:
            with pytest.raises(FullMarketProtocolError) as error:
                source.execution_config()
            if fault == "http":
                assert error.value.retryable and error.value.retry_after == 12
        else:
            assert source.execution_config()["execution_profile"] == "full_market"
            source.execution_config()
            assert len(requests) == 2


@pytest.mark.parametrize(
    "code,kind,status,accepted",
    [
        ("PROVIDER_WORK_FROZEN_FEED", "daily", 409, True),
        ("PROVIDER_WORK_CONFLICT", "daily", 409, False),
        ("PROVIDER_WORK_FROZEN_FEED", "maintenance", 409, False),
        ("PROVIDER_WORK_FROZEN_FEED", "daily", 403, False),
    ],
)
def test_only_proven_same_daily_frozen_feed_can_skip_enqueue(
    tmp_path, code, kind, status, accepted
):
    runtime, source, _ = _runtime(tmp_path)
    calls = []
    body = {"stable_key": "daily:full_market:us_equity_eod:2026-11-09", "kind": kind}

    def conflict(*args):
        calls.append(args)
        raise FullMarketProtocolError("conflict", status_code=status, code=code)

    source.request = conflict
    if accepted:
        runtime._enqueue(body)
        runtime._enqueue(body)
        assert len(calls) == 1
    else:
        with pytest.raises(FullMarketProtocolError):
            runtime._enqueue(body)
        assert not runtime.enqueued_keys
    runtime.close()


def test_metadata_alone_cannot_install_an_unknown_adapter(monkeypatch):
    import findb_fetcher.execution_config as module

    value = publication("finlab", profile="full_market", environment="local")
    value["feeds"] = [value["feeds"][0]]
    value["feeds"][0]["dataset_key"] = "tw_unknown_eod"
    monkeypatch.setattr(module, "acquisition_feeds", lambda provider: value["feeds"])
    signed(value)
    with pytest.raises(ValueError, match="Unknown"):
        resolve(value)
