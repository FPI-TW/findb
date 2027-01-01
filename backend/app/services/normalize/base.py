"""
Base Normalizer class for data normalization.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import case, false, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import (
    MANUAL_CORRECTION_PRIORITY,
    Instrument,
    InstrumentIdentifier,
    InstrumentStats,
    MarketDataEOD,
    TradingCalendar,
)
from app.models.registry import DQIssue, IngestionRun
from app.services.delivery_monitor import settle_run_summaries
from app.services.dq.validators import DQIssueRecord, DQValidator
from app.services.index_quality import zero_volume_keeps_stored
from app.services.normalize.exchange_overlay import (
    EXCHANGE_QUOTE_MARKETS,
    apply_exchange_quote,
    lock_quote_date,
)
from app.services.normalize.types import InstrumentResolvableRecord, MappedRecord
from app.services.provider_metadata import acquisition_feed
from app.services.split_checks import SPLIT_CHECKED_DATASETS, SplitChecker
from app.utils import utc_now, uuid7
from app.utils.datetime_utils import ensure_utc, parse_datetime
from app.vocabulary import normalize_asset_class, normalize_market


@dataclass
class NormalizeResult:
    """Result of normalization process."""

    run_id: UUID
    total_records: int = 0
    success_records: int = 0
    failed_records: int = 0
    precedence_rejected_records: int = 0
    dq_issues: list[DQIssueRecord] = field(default_factory=list)
    error_message: Optional[str] = None


class EODPartitionUnavailableError(RuntimeError):
    """The migration-owned yearly EOD partition is not attached."""


class BaseNormalizer(ABC):
    """
    Abstract base class for data normalizers.
    Each market/dataset type should implement its own normalizer.
    """

    dataset_key: str = ""
    asset_class: str = ""
    market: str = ""

    def __init__(self, db: AsyncSession, dataset_config: dict | None = None):
        self.db = db
        self.dataset_config = dataset_config or {}
        self.dq_validator = DQValidator()
        self._flush_interval = 1000
        self._instrument_cache: dict[tuple[str, str, str], Instrument] = {}
        self._identifier_cache: dict[tuple[str, str, str, str], Instrument | None] = {}
        self._identifier_exists_cache: set[tuple[str, str]] = set()
        self._trading_day_cache: set[tuple[str, date]] = set()
        self._eod_partition_cache: set[int] = set()
        # Members whose stored trade-time bar the split check kept: delivered, not
        # rewritten (#606). Recorded as this run's member evidence.
        self._kept_members: set[str] = set()

    def _parse_decimal(self, value: Any) -> Optional[Decimal]:
        """Parse value into Decimal."""
        if value is None:
            return None
        try:
            return Decimal(str(value))
        except (TypeError, ValueError):
            return None

    def _parse_int(self, value: Any) -> Optional[int]:
        """Parse value into int."""
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _parse_trade_date(self, value: Any) -> Optional[datetime]:
        """Parse trade date into UTC-aware datetime."""
        if value is None:
            return None
        if isinstance(value, datetime):
            return ensure_utc(value)
        if isinstance(value, date):
            return ensure_utc(datetime.combine(value, time.min))
        try:
            return ensure_utc(parse_datetime(str(value)))
        except ValueError:
            return None

    def _source_control_values(self, source: str | None) -> tuple[int, datetime]:
        """Resolve deterministic source precedence and provider fetch time."""
        normalized_source = (source or "").strip().lower()
        precedence = self.dataset_config.get("source_precedence", [])
        if isinstance(precedence, dict):
            priority = int(precedence.get(normalized_source, 1000))
        elif isinstance(precedence, list):
            normalized = [str(item).strip().lower() for item in precedence]
            priority = (
                normalized.index(normalized_source) if normalized_source in normalized else 1000
            )
        else:
            priority = 1000

        fetched_at = self.dataset_config.get("_ingest_fetched_at")
        if isinstance(fetched_at, datetime):
            return priority, ensure_utc(fetched_at)
        if fetched_at:
            try:
                return priority, ensure_utc(parse_datetime(str(fetched_at)))
            except ValueError:
                pass
        return priority, utc_now()

    @staticmethod
    def _incoming_source_wins(table, excluded):
        return (table.c.source_priority != MANUAL_CORRECTION_PRIORITY) & (
            (excluded.source_priority < table.c.source_priority)
            | (
                (excluded.source_priority == table.c.source_priority)
                & (
                    table.c.source_fetched_at.is_(None)
                    | (excluded.source_fetched_at >= table.c.source_fetched_at)
                )
            )
        )

    @abstractmethod
    def map_fields(self, raw_data: dict) -> list[Any]:
        """
        Map raw data fields to canonical format.
        Must be implemented by subclasses.

        Args:
            raw_data: The raw payload data

        Returns:
            List of mapped records
        """
        pass

    async def _maybe_flush(self, processed_count: int) -> None:
        """Flush periodically so large runs surface DB errors earlier."""
        if processed_count > 0 and processed_count % self._flush_interval == 0:
            await self.db.flush()

    async def get_or_create_instrument(
        self,
        symbol: str,
        name: Optional[str] = None,
        currency: Optional[str] = None,
        market: Optional[str] = None,
        asset_class: Optional[str] = None,
    ) -> Instrument:
        """Get existing instrument or create new one."""
        instrument_market = normalize_market(market or self.market)
        effective_asset_class = normalize_asset_class(asset_class or self.asset_class)
        cache_key = (effective_asset_class, instrument_market, symbol)
        cached = self._instrument_cache.get(cache_key)
        if cached is not None:
            return cached

        now = utc_now()
        insert_stmt = insert(Instrument).values(
            instrument_id=uuid7(),
            asset_class=effective_asset_class,
            market=instrument_market,
            symbol=symbol,
            name=name,
            currency=currency,
            status="active",
            created_at=now,
            updated_at=now,
        )
        stmt = insert_stmt.on_conflict_do_update(
            constraint="uq_instrument",
            set_={
                "name": func.coalesce(Instrument.name, insert_stmt.excluded.name),
                "currency": func.coalesce(Instrument.currency, insert_stmt.excluded.currency),
                "updated_at": now,
            },
        ).returning(Instrument.instrument_id)
        instrument_id = (await self.db.execute(stmt)).scalar_one()
        instrument = await self.db.get(Instrument, instrument_id)
        if instrument is None:
            raise RuntimeError("Instrument upsert did not return a persisted row")
        self._instrument_cache[cache_key] = instrument
        return instrument

    async def get_instrument_by_identifier(
        self,
        identifier_type: str,
        identifier_value: str,
        market: Optional[str] = None,
        asset_class: Optional[str] = None,
    ) -> Optional[Instrument]:
        """Resolve instrument using identifier mapping."""
        instrument_market = normalize_market(market or self.market)
        effective_asset_class = normalize_asset_class(asset_class or self.asset_class)
        cache_key = (identifier_type, identifier_value, effective_asset_class, instrument_market)
        if cache_key in self._identifier_cache:
            return self._identifier_cache[cache_key]

        stmt = (
            select(Instrument)
            .join(
                InstrumentIdentifier,
                Instrument.instrument_id == InstrumentIdentifier.instrument_id,
            )
            .where(
                InstrumentIdentifier.id_type == identifier_type,
                InstrumentIdentifier.id_value == identifier_value,
                Instrument.asset_class == effective_asset_class,
                Instrument.market == instrument_market,
            )
        )
        result = await self.db.execute(stmt)
        instrument = result.scalar_one_or_none()
        self._identifier_cache[cache_key] = instrument
        if instrument is not None:
            instrument_cache_key = (
                instrument.asset_class,
                instrument.market,
                instrument.symbol,
            )
            self._instrument_cache[instrument_cache_key] = instrument
        return instrument

    async def ensure_instrument_identifier(
        self,
        instrument_id: UUID,
        identifier_type: str,
        identifier_value: str,
    ) -> None:
        """Ensure instrument identifier mapping exists."""
        cache_key = (identifier_type, identifier_value)
        if cache_key in self._identifier_exists_cache:
            return

        stmt = insert(InstrumentIdentifier).values(
            id=uuid7(),
            instrument_id=instrument_id,
            id_type=identifier_type,
            id_value=identifier_value,
            source="normalize",
            created_at=utc_now(),
        )
        stmt = stmt.on_conflict_do_nothing(constraint="uq_identifier")
        await self.db.execute(stmt)
        self._identifier_exists_cache.add(cache_key)

    async def resolve_instrument(self, record: InstrumentResolvableRecord) -> Instrument:
        """Resolve instrument by identifier mapping or symbol."""
        record_market = normalize_market(getattr(record, "market", None) or self.market)
        record_asset_class = normalize_asset_class(
            getattr(record, "asset_class", None) or self.asset_class
        )
        if record.identifier_type and record.identifier_value:
            instrument = await self.get_instrument_by_identifier(
                record.identifier_type,
                record.identifier_value,
                market=record_market,
                asset_class=record_asset_class,
            )
            if instrument:
                name = getattr(record, "name", None)
                if instrument.name is None and name:
                    # Same rule as the symbol upsert: a name is filled, never replaced.
                    instrument.name = name
                    instrument.updated_at = utc_now()
                return instrument

        symbol = record.symbol or record.identifier_value or ""
        instrument = await self.get_or_create_instrument(
            symbol=symbol,
            name=record.name,
            currency=getattr(record, "currency", None),
            market=record_market,
            asset_class=record_asset_class,
        )

        if record.identifier_type and record.identifier_value:
            await self.ensure_instrument_identifier(
                instrument.instrument_id,
                record.identifier_type,
                record.identifier_value,
            )
            identifier_cache_key = (
                record.identifier_type,
                record.identifier_value,
                record_asset_class,
                record_market,
            )
            self._identifier_cache[identifier_cache_key] = instrument

        return instrument

    async def get_or_create_trading_day(
        self,
        trade_date: datetime | date,
        market: Optional[str] = None,
    ) -> None:
        """Ensure trading calendar entry exists for market/date."""
        trade_date_value = trade_date.date() if isinstance(trade_date, datetime) else trade_date
        calendar_market = normalize_market(market or self.market)
        cache_key = (calendar_market, trade_date_value)
        if cache_key in self._trading_day_cache:
            return

        stmt = select(TradingCalendar).where(
            TradingCalendar.market == calendar_market,
            TradingCalendar.trade_date == trade_date_value,
        )
        result = await self.db.execute(stmt)
        calendar = result.scalar_one_or_none()
        if calendar:
            self._trading_day_cache.add(cache_key)
            return

        # 並行 normalize 多個 chunk 時可能同時嘗試插入相同 (market, trade_date)。
        # 使用 ON CONFLICT DO NOTHING 避免 UniqueViolation 中斷整個 session。
        upsert_stmt = (
            insert(TradingCalendar)
            .values(
                id=uuid7(),
                market=calendar_market,
                trade_date=trade_date_value,
                is_open=True,
                day_status="open",
                source_kind="observed_ingestion",
                revision=0,
            )
            .on_conflict_do_nothing(constraint="uq_calendar")
        )
        await self.db.execute(upsert_stmt)
        self._trading_day_cache.add(cache_key)

    async def upsert_eod(
        self,
        instrument_id: UUID,
        record: MappedRecord,
        run_id: UUID,
        *,
        insert_only: bool = False,
        replace_factset: bool = False,
    ) -> bool:
        """
        Upsert EOD data record.

        Returns:
            True if successful, False otherwise
        """
        trade_date_value = (
            record.trade_date.date()
            if isinstance(record.trade_date, datetime)
            else record.trade_date
        )
        await self.ensure_eod_partition(trade_date_value)
        source_priority, source_fetched_at = self._source_control_values(record.source)

        stmt = insert(MarketDataEOD).values(
            instrument_id=instrument_id,
            trade_date=trade_date_value,
            open=record.open,
            high=record.high,
            low=record.low,
            close=record.close,
            volume=record.volume,
            total_ticks=record.total_ticks,
            turnover=record.turnover,
            source=record.source,
            source_priority=source_priority,
            source_fetched_at=source_fetched_at,
            field_sources=None,
            asof_ts=utc_now(),
            run_id=run_id,
            created_at=utc_now(),
            updated_at=utc_now(),
        )

        # On conflict, update only when data has actually changed
        t = MarketDataEOD.__table__
        volume: Any = stmt.excluded.volume
        if zero_volume_keeps_stored(record.source, record.asset_class):
            # A preliminary 0 from the same source keeps the volume already filled in;
            # the prices are still replaced (#680).
            volume = case(
                (
                    (stmt.excluded.volume == 0)
                    & (t.c.volume > 0)
                    & (t.c.source == stmt.excluded.source),
                    t.c.volume,
                ),
                else_=stmt.excluded.volume,
            )
        wins = self._incoming_source_wins(t, stmt.excluded)
        if insert_only:
            wins = false()
        elif record.market == "HK" and record.asset_class == "equity":
            wins = wins & (t.c.source == stmt.excluded.source)
            if replace_factset and record.source == "fmp":
                # Recheck the current row atomically, including a concurrent manual edit.
                wins = wins | (
                    (t.c.source == "factset") & (t.c.source_priority != MANUAL_CORRECTION_PRIORITY)
                )
        stmt = stmt.on_conflict_do_update(
            index_elements=["instrument_id", "trade_date"],
            set_={
                "open": stmt.excluded.open,
                "high": stmt.excluded.high,
                "low": stmt.excluded.low,
                "close": stmt.excluded.close,
                "volume": volume,
                "total_ticks": stmt.excluded.total_ticks,
                "turnover": stmt.excluded.turnover,
                "source": stmt.excluded.source,
                "source_priority": stmt.excluded.source_priority,
                "source_fetched_at": stmt.excluded.source_fetched_at,
                # Every value is the incoming source's again; an exchange
                # quote re-applies its fields after this write.
                "field_sources": stmt.excluded.field_sources,
                "asof_ts": stmt.excluded.asof_ts,
                "run_id": stmt.excluded.run_id,
                "updated_at": stmt.excluded.updated_at,
            },
            where=wins,
        )

        returning_stmt = stmt.returning(MarketDataEOD.instrument_id)
        applied = (await self.db.execute(returning_stmt)).scalar_one_or_none() is not None
        if applied:
            await self.update_instrument_stats(
                instrument_id,
                trade_date_value,
                latest_price=record.close,
            )
        # Refresh ORM state for follow-up reads while dropping cached Instrument
        # instances that would otherwise become expired and unsafe to reuse in the
        # remaining async batch.
        self.db.expire_all()
        self._instrument_cache.clear()
        self._identifier_cache.clear()
        return applied

    async def correct_from_exchange_quote(
        self, instrument_id: UUID, trade_date: date, run_id: UUID
    ) -> list[DQIssueRecord]:
        """Apply the stored exchange quote to the EOD row; return its difference warnings.

        The caller holds ``lock_quote_date`` for the date since before its own write.
        """
        overlay = await apply_exchange_quote(
            self.db, instrument_id=instrument_id, trade_date=trade_date, run_id=run_id
        )
        if overlay is None:
            return []
        if overlay.close is not None:
            await self.update_instrument_stats(
                instrument_id, trade_date, latest_price=overlay.close
            )
        return overlay.issues

    async def update_instrument_stats(
        self,
        instrument_id: UUID,
        trade_date_value: date,
        latest_price: Decimal | None = None,
        update_latest: bool = True,
    ) -> None:
        """Maintain instrument read stats after canonical time-series writes."""
        now = utc_now()
        stmt = insert(InstrumentStats).values(
            instrument_id=instrument_id,
            first_trade_date=trade_date_value,
            latest_trade_date=trade_date_value if update_latest else None,
            latest_price=latest_price,
            eod_first_date=trade_date_value,
            eod_latest_date=trade_date_value if update_latest else None,
            eod_latest_close=latest_price,
            updated_at=now,
        )
        excluded = stmt.excluded
        stats = InstrumentStats.__table__
        stmt = stmt.on_conflict_do_update(
            index_elements=["instrument_id"],
            set_={
                "first_trade_date": func.least(
                    stats.c.first_trade_date,
                    excluded.first_trade_date,
                ),
                "latest_trade_date": case(
                    (
                        excluded.latest_trade_date.is_not(None)
                        & (
                            stats.c.latest_trade_date.is_(None)
                            | (excluded.latest_trade_date >= stats.c.latest_trade_date)
                        ),
                        excluded.latest_trade_date,
                    ),
                    else_=stats.c.latest_trade_date,
                ),
                "latest_price": case(
                    (
                        excluded.latest_trade_date.is_not(None)
                        & (
                            stats.c.latest_trade_date.is_(None)
                            | (excluded.latest_trade_date >= stats.c.latest_trade_date)
                        ),
                        excluded.latest_price,
                    ),
                    else_=stats.c.latest_price,
                ),
                "eod_first_date": func.least(
                    stats.c.eod_first_date,
                    excluded.eod_first_date,
                ),
                "eod_latest_date": case(
                    (
                        excluded.eod_latest_date.is_not(None)
                        & (
                            stats.c.eod_latest_date.is_(None)
                            | (excluded.eod_latest_date >= stats.c.eod_latest_date)
                        ),
                        excluded.eod_latest_date,
                    ),
                    else_=stats.c.eod_latest_date,
                ),
                "eod_latest_close": case(
                    (
                        excluded.eod_latest_date.is_not(None)
                        & (
                            stats.c.eod_latest_date.is_(None)
                            | (excluded.eod_latest_date >= stats.c.eod_latest_date)
                        ),
                        excluded.eod_latest_close,
                    ),
                    else_=stats.c.eod_latest_close,
                ),
                "updated_at": now,
            },
        )
        await self.db.execute(stmt)

    async def ensure_eod_partition(self, trade_date_value: date) -> None:
        """Fail closed unless the migration-owned yearly EOD partition is attached."""
        year = trade_date_value.year
        if year in self._eod_partition_cache:
            return
        partition_name = f"market_data_eod_y{year}"
        attached = await self.db.scalar(
            text("""
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_inherits
                    JOIN pg_class AS child ON child.oid = pg_inherits.inhrelid
                    JOIN pg_class AS parent ON parent.oid = pg_inherits.inhparent
                    WHERE parent.oid = to_regclass('public.market_data_eod')
                      AND child.relnamespace = parent.relnamespace
                      AND child.relname = :partition_name
                )
                """),
            {"partition_name": partition_name},
        )
        if attached is not True:
            raise EODPartitionUnavailableError(
                f"migration-owned EOD partition is unavailable for year {year}"
            )
        self._eod_partition_cache.add(year)

    async def check_duplicate_in_db(
        self,
        instrument_id: UUID,
        trade_date: datetime | date,
    ) -> bool:
        """Check if instrument/trade_date already exists in the database."""
        trade_date_value = trade_date.date() if isinstance(trade_date, datetime) else trade_date
        stmt = select(MarketDataEOD.instrument_id).where(
            MarketDataEOD.instrument_id == instrument_id,
            MarketDataEOD.trade_date == trade_date_value,
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none() is not None

    def _check_delisted_instrument(
        self,
        instrument: Instrument,
        trade_date: datetime | date | None,
        raw_data: Optional[dict],
    ) -> Optional[DQIssueRecord]:
        if instrument.status != "delisted":
            return None

        if trade_date is None:
            return DQIssueRecord(
                issue_type="DELISTED_NO_TRADE_DATE",
                severity="error",
                description=f"Instrument {instrument.symbol} is delisted but trade_date is missing",
                raw_data=raw_data,
            )

        trade_date_value = trade_date.date() if isinstance(trade_date, datetime) else trade_date

        if instrument.delisted_date is None:
            return DQIssueRecord(
                issue_type="DELISTED_NO_DATE",
                severity="error",
                description=(
                    f"Instrument {instrument.symbol} is delisted but delisted_date is missing"
                ),
                trade_date=trade_date if isinstance(trade_date, datetime) else None,
                raw_data=raw_data,
            )

        if trade_date_value > instrument.delisted_date:
            return DQIssueRecord(
                issue_type="DELISTED_AFTER_DATE",
                severity="error",
                description=(
                    f"Instrument {instrument.symbol} delisted on {instrument.delisted_date}, "
                    f"trade_date {trade_date_value}"
                ),
                trade_date=trade_date if isinstance(trade_date, datetime) else None,
                raw_data=raw_data,
            )

        return None

    async def record_dq_issue(
        self,
        issue: DQIssueRecord,
        run_id: UUID,
        instrument_id: Optional[UUID] = None,
    ):
        """Record a DQ issue in the database."""
        dq_issue = DQIssue(
            id=uuid7(),
            run_id=run_id,
            instrument_id=instrument_id,
            trade_date=issue.trade_date,
            issue_type=issue.issue_type,
            severity=issue.severity,
            description=issue.description,
            raw_data=issue.raw_data,
            resolved=False,
            created_at=utc_now(),
        )
        self.db.add(dq_issue)

    async def record_precedence_rejection_summary(
        self,
        result: NormalizeResult,
        run_id: UUID,
    ) -> None:
        """Persist one warning when source precedence skips canonical writes."""
        count = result.precedence_rejected_records
        if count == 0:
            return
        issue = DQIssueRecord(
            issue_type="SOURCE_PRECEDENCE_REJECTED",
            severity="warning",
            description=(
                f"Source precedence rejected {count} canonical "
                f"{'write' if count == 1 else 'writes'}"
            ),
            raw_data={"rejected_records": count},
        )
        await self.record_dq_issue(issue, run_id)
        result.dq_issues.append(issue)

    async def update_run_status(
        self,
        run_id: UUID,
        status: str,
        total: int,
        success: int,
        failed: int,
        error_msg: Optional[str] = None,
    ):
        """Update ingestion run status."""
        stmt = select(IngestionRun).where(IngestionRun.run_id == run_id)
        result = await self.db.execute(stmt)
        run = result.scalar_one_or_none()

        if run:
            run.status = status
            run.total_records = total
            run.success_records = success
            run.failed_records = failed
            run.error_message = error_msg
            if status == "processing" and not run.started_at:
                run.started_at = utc_now()
            if status in ("completed", "completed_with_errors", "failed"):
                run.completed_at = utc_now()
            if status in ("completed", "completed_with_errors"):
                from app.services.delivery_evidence import record_delivery_evidence

                await record_delivery_evidence(self.db, run, kept=self._kept_members)
            # Processing moves no summary field. A queue caller publishes the
            # terminal summary and resolves the alert once, after it settles the
            # run's final fields.
            from app.services.delivery_plan_summary import TERMINAL_RUN_STATUSES

            if status in TERMINAL_RUN_STATUSES and not self.dataset_config.get(
                "_defer_summary_refresh"
            ):
                await settle_run_summaries(self.db, run)

    def _build_processing_error_issue(
        self,
        record: MappedRecord,
        exc: Exception,
    ) -> DQIssueRecord:
        """Convert an unexpected record-level exception into a persisted DQ issue."""
        description = str(exc).strip()
        if description:
            description = f"{type(exc).__name__}: {description}"
        else:
            description = type(exc).__name__

        return DQIssueRecord(
            issue_type="processing_error",
            severity="error",
            description=description,
            trade_date=record.trade_date if isinstance(record.trade_date, datetime) else None,
            raw_data=record.raw_data,
        )

    def _summarize_processing_errors(self, issues: list[DQIssueRecord]) -> Optional[str]:
        """Build a compact run-level summary for unexpected processing errors."""
        processing_errors = [issue for issue in issues if issue.issue_type == "processing_error"]
        if not processing_errors:
            return None

        samples: list[str] = []
        seen: set[str] = set()
        for issue in processing_errors:
            description = issue.description.strip() if issue.description else issue.issue_type
            if description in seen:
                continue
            seen.add(description)
            samples.append(description)
            if len(samples) == 3:
                break

        joined_samples = "; ".join(samples)
        if len(processing_errors) == 1:
            return f"Processing error: {joined_samples}"
        return f"{len(processing_errors)} processing errors. Samples: {joined_samples}"

    async def _split_checker(self, run_id: UUID) -> SplitChecker | None:
        """The run's split checks, when its dataset takes them (US equity bars)."""
        run = await self.db.get(IngestionRun, run_id)
        check = SPLIT_CHECKED_DATASETS.get(run.dataset_key) if run is not None else None
        if check is None:
            return None
        _, fetched_at = self._source_control_values(None)
        return SplitChecker(self.db, check, fetched_at=fetched_at)

    async def process(
        self, raw_payload: dict, run_id: UUID, *, commit: bool = True
    ) -> NormalizeResult:
        """
        Main processing method.

        Args:
            raw_payload: The raw data payload
            run_id: The ingestion run ID

        Returns:
            NormalizeResult with processing statistics
        """
        result = NormalizeResult(run_id=run_id)

        try:
            # Update run status to processing
            await self.update_run_status(run_id, "processing", 0, 0, 0)

            # Map fields
            mapped_records = self.map_fields(raw_payload)
            result.total_records = len(mapped_records)

            seen_keys: set[tuple[str, str, datetime]] = set()
            processed_records = 0
            split_checker = await self._split_checker(run_id)
            run = (
                await self.db.get(IngestionRun, run_id)
                if self.market == "HK" and self.asset_class == "equity"
                else None
            )
            historical = run is not None and run.delivery_mode == "backfill"
            retry_days = None
            replace_factset_on = None
            if historical and run is not None and run.dataset_key == "hk_equity_fmp_eod":
                from app.services.hk_equity import historical_policy

                retry_days, replace_factset_on = await historical_policy(self.db, run_id)
            hk_gate = run is not None and (
                run.dataset_key == "hk_equity_fmp_eod"
                or (
                    run.dataset_key == "hk_equity_eod"
                    and historical
                    and acquisition_feed("factset", "hk_equity_eod") is None
                )
            )

            for record in mapped_records:
                instrument: Instrument | None = None
                try:
                    # Validate record
                    issues = self.dq_validator.validate_eod(record, seen_keys=seen_keys)
                    blocking_issues = [i for i in issues if i.severity == "error"]

                    if blocking_issues:
                        # Record DQ issues and skip
                        for issue in issues:
                            await self.record_dq_issue(issue, run_id)
                            result.dq_issues.append(issue)
                        result.failed_records += 1
                        continue

                    # Resolve instrument (identifier mapping or symbol)
                    instrument = await self.resolve_instrument(record)

                    delisted_issue = self._check_delisted_instrument(
                        instrument,
                        record.trade_date,
                        record.raw_data,
                    )
                    if delisted_issue:
                        issues.append(delisted_issue)
                        for issue in issues:
                            await self.record_dq_issue(
                                issue,
                                run_id,
                                instrument.instrument_id,
                            )
                            result.dq_issues.append(issue)
                        result.failed_records += 1
                        continue

                    # Ensure trading calendar entry
                    await self.get_or_create_trading_day(record.trade_date, market=record.market)

                    blocking_issues = [i for i in issues if i.severity == "error"]
                    if blocking_issues:
                        for issue in issues:
                            await self.record_dq_issue(
                                issue,
                                run_id,
                                instrument.instrument_id,
                            )
                            result.dq_issues.append(issue)
                        result.failed_records += 1
                        continue

                    split_outcome = None
                    if split_checker is not None and instrument.market == "US":
                        split_outcome = await split_checker.check_bar(
                            instrument.instrument_id, record
                        )
                        issues.extend(split_outcome.issues)
                        if split_outcome.kept:
                            # The stored trade-time bar stays: the member has its data.
                            self._kept_members.add(instrument.symbol)
                            for issue in issues:
                                await self.record_dq_issue(
                                    issue,
                                    run_id,
                                    instrument.instrument_id,
                                )
                                result.dq_issues.append(issue)
                            result.success_records += 1
                            continue
                        if split_outcome.blocked:
                            for issue in issues:
                                await self.record_dq_issue(
                                    issue,
                                    run_id,
                                    instrument.instrument_id,
                                )
                                result.dq_issues.append(issue)
                            result.failed_records += 1
                            continue
                        record = split_outcome.record

                    record_asset_class = getattr(record, "asset_class", None) or self.asset_class
                    if record_asset_class == "equity":
                        continuity_issue = (
                            await self.dq_validator.check_corporate_action_continuity(
                                self.db,
                                instrument.instrument_id,
                                record,
                            )
                        )
                        if continuity_issue:
                            issues.append(continuity_issue)

                    # Record non-blocking issues
                    for issue in issues:
                        await self.record_dq_issue(
                            issue,
                            run_id,
                            instrument.instrument_id,
                        )
                        result.dq_issues.append(issue)

                    # Upsert EOD data
                    instrument_id = instrument.instrument_id
                    quoted_market = instrument.market in EXCHANGE_QUOTE_MARKETS
                    trade_day = (
                        record.trade_date.date()
                        if isinstance(record.trade_date, datetime)
                        else record.trade_date
                    )
                    if quoted_market:
                        await lock_quote_date(
                            self.db, instrument.market, trade_day, exclusive=False
                        )
                    unverified = False
                    if hk_gate:
                        from app.services.hk_equity import check_bar, mark_unverified

                        issue_hk, unverified = await check_bar(
                            self.db,
                            record,
                            instrument,
                            historical=historical,
                            retry_days=retry_days,
                        )
                        if issue_hk:
                            await self.record_dq_issue(issue_hk, run_id, instrument_id)
                            result.dq_issues.append(issue_hk)
                            result.failed_records += 1
                            continue
                    applied = await self.upsert_eod(
                        instrument_id,
                        record,
                        run_id,
                        insert_only=retry_days is not None,
                        replace_factset=hk_gate
                        and not unverified
                        and trade_day == replace_factset_on,
                    )
                    if applied and unverified:
                        await mark_unverified(self.db, instrument_id, trade_day, run_id)
                    if applied:
                        result.success_records += 1
                        if split_checker is not None and split_outcome is not None:
                            await split_checker.record_write(instrument_id, split_outcome, run_id)
                    else:
                        result.precedence_rejected_records += 1
                    if applied and quoted_market:
                        for issue in await self.correct_from_exchange_quote(
                            instrument_id, trade_day, run_id
                        ):
                            await self.record_dq_issue(issue, run_id, instrument_id)
                            result.dq_issues.append(issue)

                except (EODPartitionUnavailableError, SQLAlchemyError):
                    raise
                except Exception as e:
                    if hk_gate:
                        # A failed official overlay must roll back the entire bar.
                        raise
                    result.failed_records += 1
                    issue = self._build_processing_error_issue(record, e)
                    await self.record_dq_issue(
                        issue,
                        run_id,
                        instrument.instrument_id if instrument is not None else None,
                    )
                    result.dq_issues.append(issue)
                finally:
                    processed_records += 1
                    await self._maybe_flush(processed_records)

            await self.record_precedence_rejection_summary(result, run_id)

            # Update final status
            status = "completed" if result.failed_records == 0 else "completed_with_errors"
            error_summary = self._summarize_processing_errors(result.dq_issues)
            await self.update_run_status(
                run_id,
                status,
                result.total_records,
                result.success_records,
                result.failed_records,
                error_summary,
            )

            if commit:
                await self.db.commit()

        except Exception:
            await self.db.rollback()
            raise

        return result
