"""Exchange-local schedule interpretation shared by Source and Admin projections."""

import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.execution_profiles import ExecutionProfile
from app.provider_catalog import CompletionDeadline, FeedDefinition
from app.schemas.execution_config import ExecutionConfigResponse, FeedSchedule, FeedScheduleView
from app.services.provider_metadata import acquisition_feed, acquisition_feeds


def describe_feed(feed: FeedDefinition) -> FeedSchedule:
    if (
        not feed.capabilities.acquisition
        or feed.schedule is None
        or feed.completion_deadline is None
        or feed.publication_retry_window_seconds is None
    ):
        raise ValueError("Feed has no acquisition schedule")
    return FeedSchedule(
        provider=feed.provider,
        dataset_key=feed.dataset_key,
        market=feed.market,
        calendar_market=feed.calendar_market,
        asset_class=feed.asset_class,
        frequency=feed.frequency,
        contract=feed.contract,
        scheduled_time=feed.schedule.local_time,
        source_timezone=feed.schedule.timezone,
        target_date_lag_days=feed.schedule.target_date_lag_days,
        publication_retry_window_seconds=feed.publication_retry_window_seconds,
        completion_deadline=feed.completion_deadline,
        bounded_monitor=feed.bounded_monitor,
    )


def next_scheduled_at(schedule: FeedSchedule, now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ValueError("Schedule clock must include timezone")
    zone = ZoneInfo(schedule.source_timezone)
    local = now.astimezone(zone)
    candidate = datetime.combine(local.date(), time.fromisoformat(schedule.scheduled_time), zone)
    if candidate <= local:
        candidate = datetime.combine(
            local.date() + timedelta(days=1), time.fromisoformat(schedule.scheduled_time), zone
        )
    return candidate.astimezone(timezone.utc)


def regular_close_at(trade_date: date, calendar: dict) -> datetime:
    """The session's close on the date, from the date's calendar day (an early close included)."""
    return datetime.combine(
        trade_date, time.fromisoformat(calendar["regular_close"]), ZoneInfo(calendar["timezone"])
    )


def waits_for_session_close(provider: str, dataset_key: str) -> bool:
    """Session results wait for the close; a pre-session feed's date does not.

    A dataset without an acquisition feed (retired, kept for history) waits.
    """
    feed = acquisition_feed(provider, dataset_key)
    return feed is None or feed.waits_for_session_close


def data_ready_at(provider: str, dataset_key: str, trade_date: date, calendar: dict) -> datetime:
    """When a trade date may first be acquired: the later of its close and its scheduled start.

    ``calendar`` is the frozen effective-calendar day (``regular_close``, ``timezone``).
    Every provider follows the same rule; a dataset without a catalog schedule
    (retired feeds kept for history) is ready at the close. A pre-session feed
    (the corporate action calendar) is ready at its scheduled start alone.
    """
    feed = acquisition_feed(provider, dataset_key)
    if feed is None or feed.schedule is None:
        return regular_close_at(trade_date, calendar)
    scheduled = datetime.combine(
        trade_date + timedelta(days=feed.schedule.target_date_lag_days),
        time.fromisoformat(feed.schedule.local_time),
        ZoneInfo(feed.schedule.timezone),
    )
    if not feed.waits_for_session_close:
        return scheduled
    return max(regular_close_at(trade_date, calendar), scheduled)


def deadline_at(policy: CompletionDeadline, trade_date: date) -> datetime:
    return datetime.combine(
        trade_date + timedelta(days=policy.trade_date_day_offset),
        time.fromisoformat(policy.local_time),
        ZoneInfo(policy.timezone),
    ).astimezone(timezone.utc)


def feed_schedule_view(provider: str, dataset_key: str, now: datetime) -> FeedScheduleView | None:
    feed = acquisition_feed(provider, dataset_key)
    if feed is None:
        return None  # Historical / retired DB rows do not become new acquisition options.
    schedule = describe_feed(feed)
    return FeedScheduleView(
        **schedule.model_dump(), next_scheduled_at=next_scheduled_at(schedule, now)
    )


def execution_config(
    provider: str, dataset_keys: list[str], profile: ExecutionProfile
) -> ExecutionConfigResponse:
    # This list is the entire authorized snapshot, not a partial update.
    feeds = [
        describe_feed(feed)
        for feed in acquisition_feeds()
        if feed.provider == provider and feed.dataset_key in dataset_keys
    ]
    feeds.sort(key=lambda feed: feed.dataset_key)
    if not feeds or {f.dataset_key for f in feeds} != set(dataset_keys):
        raise ValueError("Source acquisition scope has no complete schedule")
    body = {
        "schema_version": 1,
        "environment": get_settings().APP_ENVIRONMENT,
        "execution_profile": profile,
        "provider": provider,
        "feeds": [feed.model_dump(mode="json") for feed in feeds],
    }
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return ExecutionConfigResponse.model_validate({**body, "schedule_digest": digest})


def completion_deadline_at(dataset_key: str, trade_date: date) -> datetime:
    """Resolve a new plan deadline; persisted plans must use their frozen value."""
    feed = next((f for f in acquisition_feeds() if f.dataset_key == dataset_key), None)
    if feed is None or feed.completion_deadline is None:
        raise ValueError("Feed has no acquisition deadline")
    return deadline_at(feed.completion_deadline, trade_date)


def latest_due_date(dataset_key: str, now: datetime) -> date:
    feed = next((f for f in acquisition_feeds() if f.dataset_key == dataset_key), None)
    if feed is None:
        raise ValueError("Feed has no acquisition schedule")
    schedule = describe_feed(feed)
    local = now.astimezone(ZoneInfo(schedule.source_timezone))
    before_trigger = local.time() < time.fromisoformat(schedule.scheduled_time)
    return local.date() - timedelta(days=schedule.target_date_lag_days + int(before_trigger))
