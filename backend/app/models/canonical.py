"""
Canonical Layer database models.
"""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, NUMERIC
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.utils import utc_now, uuid7
from app.vocabulary import sql_asset_class_check, sql_market_check


class Instrument(Base):
    """
    Instrument master table.
    Stores all tradeable instruments across markets.
    """

    __tablename__ = "instruments"
    __table_args__ = (
        CheckConstraint(
            sql_asset_class_check("asset_class"),
            name="instrument_asset_class_valid",
        ),
        CheckConstraint(sql_market_check("market"), name="instrument_market_valid"),
        UniqueConstraint("asset_class", "market", "symbol", name="uq_instrument"),
        Index("idx_inst_market", "market"),
        Index("idx_inst_status", "status"),
    )

    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    asset_class: Mapped[str] = mapped_column(String(20), nullable=False)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    currency: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    timezone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active")
    listed_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    delisted_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    extra: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    # Relationships
    identifiers: Mapped[list["InstrumentIdentifier"]] = relationship(back_populates="instrument")
    eod_data: Mapped[list["MarketDataEOD"]] = relationship(back_populates="instrument")
    minute_data: Mapped[list["MarketDataMinute"]] = relationship(back_populates="instrument")
    corporate_actions: Mapped[list["CorporateAction"]] = relationship(back_populates="instrument")
    futures_contracts: Mapped[list["FuturesContract"]] = relationship(back_populates="instrument")
    futures_eod: Mapped[list["FuturesContractEOD"]] = relationship(back_populates="instrument")
    futures_continuous_eod: Mapped[list["FuturesContinuousEOD"]] = relationship(
        back_populates="instrument"
    )
    stats: Mapped[Optional["InstrumentStats"]] = relationship(back_populates="instrument")
    etf_details: Mapped[Optional["ETFDetails"]] = relationship(back_populates="instrument")
    bond_details: Mapped[Optional["BondDetails"]] = relationship(back_populates="instrument")
    bond_eod: Mapped[list["BondEOD"]] = relationship(back_populates="instrument")


class InstrumentStats(Base):
    """Materialized read stats for instrument list/detail endpoints."""

    __tablename__ = "instrument_stats"

    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id", ondelete="CASCADE"),
        primary_key=True,
    )
    first_trade_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    latest_trade_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    latest_price: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    eod_first_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    eod_latest_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    eod_latest_close: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    futures_first_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    futures_latest_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    minute_first_bar_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    minute_latest_bar_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    minute_latest_close: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    instrument: Mapped["Instrument"] = relationship(back_populates="stats")


class InstrumentIdentifier(Base):
    """
    Instrument identifier mapping table.
    Maps various identifier types (Bloomberg, ISIN, CUSIP, etc.) to instruments.
    """

    __tablename__ = "instrument_identifiers"
    __table_args__ = (
        UniqueConstraint(
            "id_type",
            "id_value",
            "valid_from",
            name="uq_identifier",
            postgresql_nulls_not_distinct=True,
        ),
        Index("idx_ident_inst", "instrument_id"),
        Index("idx_ident_type_value", "id_type", "id_value"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id"),
        nullable=False,
    )
    id_type: Mapped[str] = mapped_column(String(30), nullable=False)
    id_value: Mapped[str] = mapped_column(String(100), nullable=False)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    valid_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    valid_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    # Relationships
    instrument: Mapped["Instrument"] = relationship(back_populates="identifiers")


class SymbolChange(Base):
    """An Owner-confirmed ticker change: from ``effective_date`` the predecessor
    trades as the successor.

    Both sides stay separate instruments.  The record states that the two series
    are one company, with the evidence the Owner relied on.  A record is retired,
    never deleted, so what was believed at any time stays auditable.  Among live
    records an instrument has at most one successor and one predecessor; a later
    change is another record (A to B, then B to C).
    """

    __tablename__ = "symbol_change"
    __table_args__ = (
        CheckConstraint("predecessor_id <> successor_id", name="distinct_sides"),
        CheckConstraint("length(btrim(evidence)) > 0", name="evidence_present"),
        CheckConstraint(
            "(retired_at IS NULL) = (retired_by IS NULL) "
            "AND (retired_at IS NULL) = (retired_reason IS NULL)",
            name="retirement_complete",
        ),
        Index(
            "uq_symbol_change_live_predecessor",
            "predecessor_id",
            unique=True,
            postgresql_where=text("retired_at IS NULL"),
        ),
        Index(
            "uq_symbol_change_live_successor",
            "successor_id",
            unique=True,
            postgresql_where=text("retired_at IS NULL"),
        ),
    )

    change_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    predecessor_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("instruments.instrument_id"), nullable=False
    )
    successor_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("instruments.instrument_id"), nullable=False
    )
    # The first trade date under the successor's symbol.
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    retired_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    retired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    predecessor: Mapped["Instrument"] = relationship(foreign_keys=[predecessor_id])
    successor: Mapped["Instrument"] = relationship(foreign_keys=[successor_id])


class SymbolChangeCandidate(Base):
    """A listing that looks like it only changed its symbol, for the Owner to judge (#919).

    Found when a release is published: a member left and another joined between
    two published releases with the same exchange, class and security name. Only a
    confirmation makes a ``SymbolChange``; a dismissal is kept so the same pair is
    not offered again.
    """

    __tablename__ = "symbol_change_candidate"
    __table_args__ = (
        UniqueConstraint(
            "market", "asset_class", "old_symbol", "new_symbol", name="uq_symbol_change_candidate"
        ),
        CheckConstraint(
            "status IN ('open', 'confirmed', 'dismissed')", name="candidate_status_valid"
        ),
        CheckConstraint("old_symbol <> new_symbol", name="candidate_distinct_symbols"),
        CheckConstraint(
            "(status = 'open') = (decided_at IS NULL) "
            "AND (decided_at IS NULL) = (decided_by IS NULL) "
            "AND (status = 'confirmed') = (change_id IS NOT NULL) "
            "AND (status <> 'dismissed' OR length(btrim(decision_note)) > 0)",
            name="candidate_decision_complete",
        ),
        Index("idx_symbol_change_candidate_status", "status", "effective_date"),
    )

    candidate_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(20), nullable=False)
    exchange: Mapped[str] = mapped_column(String(30), nullable=False)
    old_symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    new_symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    old_name: Mapped[str] = mapped_column(String(200), nullable=False)
    new_name: Mapped[str] = mapped_column(String(200), nullable=False)
    # The effective date of the first release listing the new symbol.
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    dataset_key: Mapped[str] = mapped_column(String(100), nullable=False)
    previous_release_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("universe_release.release_id", ondelete="RESTRICT"),
        nullable=False,
    )
    release_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("universe_release.release_id", ondelete="RESTRICT"),
        nullable=False,
    )
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    decided_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    change_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("symbol_change.change_id"), nullable=True
    )


class TradingCalendar(Base):
    """
    Trading calendar for different markets.
    """

    __tablename__ = "trading_calendar"
    __table_args__ = (
        CheckConstraint(sql_market_check("market"), name="calendar_market_valid"),
        CheckConstraint(
            "day_status IN ('open', 'closed', 'settlement_only')",
            name="calendar_day_status_valid",
        ),
        CheckConstraint(
            "is_open = (day_status = 'open')",
            name="calendar_is_open_consistent",
        ),
        UniqueConstraint("market", "trade_date", name="uq_calendar"),
        Index("idx_cal_market_date", "market", "trade_date"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    is_open: Mapped[bool] = mapped_column(Boolean, default=True)
    # Existing ingestion rows are observational only.  A managed calendar row is
    # associated with a published/draft CalendarYearRevision instead.
    day_status: Mapped[Literal["open", "closed", "settlement_only"]] = mapped_column(
        String(20), nullable=False, default="open", server_default="open"
    )
    session_open: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    session_close: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    holiday_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_kind: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="observed_ingestion",
        server_default="observed_ingestion",
    )
    source_reference: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    import_batch_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, server_default=text("now()")
    )


class CalendarMarket(Base):
    """Explicit, independently managed market defaults for annual calendars."""

    __tablename__ = "calendar_market"
    __table_args__ = (
        CheckConstraint(sql_market_check("market"), name="calendar_market_code_valid"),
    )

    market: Mapped[str] = mapped_column(String(10), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    weekend_days: Mapped[list[int]] = mapped_column(JSONB, nullable=False, default=list)
    default_session_open: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    default_session_close: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class CalendarYearRevision(Base):
    """A complete market/year calendar revision, draft until explicitly published."""

    __tablename__ = "calendar_year_revision"
    __table_args__ = (
        UniqueConstraint("market", "year", "revision", name="uq_calendar_year_revision"),
        Index("idx_calendar_year_revision_lookup", "market", "year", "status"),
        Index(
            "uq_calendar_year_published",
            "market",
            "year",
            unique=True,
            postgresql_where=text("status = 'published'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[Literal["draft", "published", "superseded"]] = mapped_column(
        String(20), nullable=False, default="draft"
    )
    expected_days: Mapped[int] = mapped_column(Integer, nullable=False)
    actual_days: Mapped[int] = mapped_column(Integer, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(30), nullable=False)
    source_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class CalendarRevisionDay(Base):
    """Immutable day projection belonging to one managed annual revision."""

    __tablename__ = "calendar_revision_day"
    __table_args__ = (
        UniqueConstraint("calendar_revision_id", "trade_date", name="uq_calendar_revision_day"),
        Index("idx_calendar_revision_day_date", "calendar_revision_id", "trade_date"),
        CheckConstraint(
            "day_status IN ('open', 'closed', 'settlement_only')",
            name="calendar_revision_day_status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    calendar_revision_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("calendar_year_revision.id", ondelete="CASCADE"),
        nullable=False,
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    day_status: Mapped[Literal["open", "closed", "settlement_only"]] = mapped_column(
        String(20), nullable=False
    )
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False)
    session_open: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    session_close: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    holiday_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_kind: Mapped[str] = mapped_column(String(30), nullable=False)


class CalendarImportBatch(Base):
    """Short-lived, sanitized preview payload; raw uploaded bytes are never retained."""

    __tablename__ = "calendar_import_batch"
    __table_args__ = (Index("idx_calendar_import_batch_lookup", "market", "year", "status"),)

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    input_format: Mapped[str] = mapped_column(String(30), nullable=False)
    detected_encoding: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    source_filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    candidate_rows: Mapped[list[dict]] = mapped_column(JSONB, nullable=False)
    summary: Mapped[dict] = mapped_column(JSONB, nullable=False)
    warnings: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    errors: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    base_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="previewed")
    created_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# Admin EOD corrections pin their row to the int4 minimum, below any dataset precedence,
# so later ingests, reruns and newer fetches never silently overwrite them.
MANUAL_CORRECTION_PRIORITY = -2_147_483_648


class MarketDataEOD(Base):
    """
    End-of-day market data.
    Stores daily OHLCV data for all instruments.
    """

    __tablename__ = "market_data_eod"
    __table_args__ = (
        Index("idx_eod_date", "trade_date"),
        {"postgresql_partition_by": "RANGE (trade_date)"},
    )

    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id"),
        primary_key=True,
        nullable=False,
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True, nullable=False)
    open: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    high: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    low: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    close: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    volume: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    total_ticks: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    turnover: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 4), nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1000, server_default=text("1000")
    )
    source_fetched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Fields whose value is not ``source``'s, e.g. ``{"close": "hkex"}`` after an
    # exchange quote corrected it or ``"manual"`` after an Admin correction.
    # Null when every value is the row source's own.
    field_sources: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    asof_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    # Relationships
    instrument: Mapped["Instrument"] = relationship(back_populates="eod_data")


_CURRENT_YEAR = date.today().year
for _year in range(_CURRENT_YEAR - 5, _CURRENT_YEAR + 6):
    event.listen(
        MarketDataEOD.__table__,
        "after_create",
        DDL(f"""
            CREATE TABLE IF NOT EXISTS market_data_eod_y{_year}
            PARTITION OF market_data_eod
            FOR VALUES FROM ('{_year}-01-01') TO ('{_year + 1}-01-01')
            """),
    )

event.listen(
    MarketDataEOD.__table__,
    "after_create",
    DDL("CREATE TABLE IF NOT EXISTS market_data_eod_default PARTITION OF market_data_eod DEFAULT"),
)


class MarketDataMinute(Base):
    """Canonical one-minute bars.

    ``volume`` is measured in shares and ``turnover`` is measured in TWD.  The
    trade date is the Taiwan local trading date; timestamps are stored by
    PostgreSQL as ``timestamptz`` and callers must supply UTC-aware values.
    """

    __tablename__ = "market_data_minute"
    __table_args__ = (
        CheckConstraint(
            "bar_end_time = bar_start_time + interval '1 minute'",
            name="market_data_minute_one_minute_interval",
        ),
        CheckConstraint(
            "signal_time = bar_end_time",
            name="market_data_minute_signal_at_bar_end",
        ),
        CheckConstraint(
            "open >= 0 AND high >= 0 AND low >= 0 AND close >= 0 "
            "AND low <= open AND low <= close AND low <= high "
            "AND high >= open AND high >= close",
            name="market_data_minute_ohlc_bounds",
        ),
        CheckConstraint(
            "volume IS NULL OR volume >= 0",
            name="market_data_minute_volume_nonnegative",
        ),
        CheckConstraint(
            "turnover IS NULL OR turnover >= 0",
            name="market_data_minute_turnover_nonnegative",
        ),
        CheckConstraint("trade_count IS NULL", name="market_data_minute_trade_count_null"),
        CheckConstraint(
            "price_adjustment = 'none'",
            name="market_data_minute_price_adjustment_none",
        ),
        CheckConstraint(
            "market_timezone = 'Asia/Taipei'",
            name="market_data_minute_timezone_taipei",
        ),
        CheckConstraint(
            "trade_date = (bar_start_time AT TIME ZONE 'Asia/Taipei')::date",
            name="market_data_minute_local_trade_date",
        ),
        Index("idx_market_data_minute_instrument_bar", "instrument_id", "bar_start_time"),
        Index("idx_market_data_minute_trade_date", "trade_date"),
        {"postgresql_partition_by": "RANGE (trade_date)"},
    )

    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id"),
        primary_key=True,
        nullable=False,
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True, nullable=False)
    bar_start_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True, nullable=False
    )
    bar_end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    signal_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    market_timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Taipei")
    open: Mapped[Decimal] = mapped_column(NUMERIC(20, 8), nullable=False)
    high: Mapped[Decimal] = mapped_column(NUMERIC(20, 8), nullable=False)
    low: Mapped[Decimal] = mapped_column(NUMERIC(20, 8), nullable=False)
    close: Mapped[Decimal] = mapped_column(NUMERIC(20, 8), nullable=False)
    volume: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    turnover: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 4), nullable=True)
    trade_count: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    price_adjustment: Mapped[str] = mapped_column(String(10), nullable=False, default="none")
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    source_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=1000)
    source_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    asof_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    instrument: Mapped["Instrument"] = relationship(back_populates="minute_data")


event.listen(
    MarketDataMinute.__table__,
    "after_create",
    DDL(
        "CREATE TABLE IF NOT EXISTS market_data_minute_default "
        "PARTITION OF market_data_minute DEFAULT"
    ),
)


class IntradayPartition(Base):
    """Index of canonical intraday objects: one symbol's trading day per row.

    The bars or ticks themselves are Parquet objects in the canonical bucket.
    A row exists only for a day that has data, and names the object currently
    holding that day (the day object while its month is open, the month object
    after compaction) with the version the store reported for it.  ``volume``
    inside the objects is measured in lots, unlike the share-based EOD and
    ``market_data_minute`` tables.
    """

    __tablename__ = "intraday_partition"
    __table_args__ = (
        CheckConstraint(
            "symbol ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,49}$'",
            name="intraday_partition_symbol_key_safe",
        ),
        CheckConstraint("row_count >= 1", name="intraday_partition_row_count_positive"),
        CheckConstraint(
            "source_raw_sha256 ~ '^[0-9a-f]{64}$' AND source_rows_sha256 ~ '^[0-9a-f]{64}$'",
            name="intraday_partition_source_sha256",
        ),
        CheckConstraint(
            "object_layout IN ('day', 'month')",
            name="intraday_partition_object_layout",
        ),
        CheckConstraint(
            "object_key <> '' AND object_etag <> ''",
            name="intraday_partition_object_present",
        ),
        Index("idx_intraday_partition_dataset_date", "dataset_key", "trade_date"),
        # Days still waiting for their month merge; small, since merged rows leave it.
        Index(
            "idx_intraday_partition_day_layout",
            "dataset_key",
            "symbol",
            "trade_date",
            postgresql_where=text("object_layout = 'day'"),
        ),
    )

    dataset_key: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"),
        primary_key=True,
    )
    symbol: Mapped[str] = mapped_column(String(50), primary_key=True)
    # Taiwan local trading date.
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    # What this day was built from: the provider's own file, the delivered rows
    # object mapped from it, and when it was fetched.  An identical redelivery
    # changes nothing and an older fetch never replaces a newer one.
    source_raw_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_rows_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    object_layout: Mapped[str] = mapped_column(String(10), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    object_etag: Mapped[str] = mapped_column(String(100), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class ExchangeReportArchive(Base):
    """One exchange report kept for good in the canonical bucket.

    An exchange deletes its daily reports after about two months, and raw objects
    expire sooner, so the report a quote was read from is copied here once, as the
    gzip the producer stored.  The object key names the gzip's own content, so a
    stored object never changes; a report already archived is not stored again,
    and a republished report is a new row and object.
    """

    __tablename__ = "exchange_report_archive"
    __table_args__ = (
        UniqueConstraint("gzip_sha256", name="uq_exchange_report_archive_gzip"),
        UniqueConstraint("object_key", name="uq_exchange_report_archive_key"),
        CheckConstraint(
            "gzip_sha256 ~ '^[0-9a-f]{64}$' AND original_sha256 ~ '^[0-9a-f]{64}$'",
            name="exchange_report_archive_sha256",
        ),
        CheckConstraint(
            "gzip_bytes >= 1 AND original_bytes >= 1",
            name="exchange_report_archive_bytes_positive",
        ),
        CheckConstraint(
            "object_key <> '' AND object_etag <> ''",
            name="exchange_report_archive_object_present",
        ),
        Index("idx_exchange_report_archive_date", "source", "trade_date", "board"),
        Index("idx_exchange_report_archive_original", "original_sha256"),
    )

    archive_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    board: Mapped[str] = mapped_column(String(10), nullable=False)
    # Exchange-local trading date the report covers.
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    gzip_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    gzip_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    original_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    original_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_url: Mapped[str] = mapped_column(String(200), nullable=False)
    source_last_modified: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_etag: Mapped[str] = mapped_column(String(100), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    object_etag: Mapped[str] = mapped_column(String(100), nullable=False)
    # The delivery that first referenced the report.
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ExchangeDailyQuote(Base):
    """A listed security's line in the exchange's official daily quotation.

    The exchange publishes no open price.  ``close`` is the exchange's closing
    price, which need not be a traded price; ``volume`` is in shares and
    ``turnover`` in the quote currency.  A suspended security has no row.
    """

    __tablename__ = "exchange_daily_quote"
    __table_args__ = (
        CheckConstraint(
            "trading_status IN ('traded', 'no_trade')",
            name="exchange_daily_quote_trading_status",
        ),
        CheckConstraint("board IN ('main', 'gem')", name="exchange_daily_quote_board"),
        CheckConstraint(
            "volume >= 0 AND turnover >= 0", name="exchange_daily_quote_volume_turnover"
        ),
        Index("idx_exchange_daily_quote_date", "trade_date"),
    )

    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id", ondelete="CASCADE"),
        primary_key=True,
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    board: Mapped[str] = mapped_column(String(10), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False)
    trading_status: Mapped[str] = mapped_column(String(10), nullable=False)
    previous_close: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    close: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    ask: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    bid: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    high: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    low: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    volume: Mapped[int] = mapped_column(BigInteger, nullable=False)
    turnover: Mapped[Decimal] = mapped_column(NUMERIC(24, 4), nullable=False)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    source_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    archive_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("exchange_report_archive.archive_id", ondelete="RESTRICT"),
        nullable=False,
    )
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class EODFieldCorrection(Base):
    """One change an exchange quote made to a ``market_data_eod`` row.

    Append-only: a row is written whenever a quote replaces a value the row's
    own source wrote, by whichever run applied it.  ``before`` and ``after``
    hold only the changed fields, as decimal strings.
    """

    __tablename__ = "eod_field_correction"
    __table_args__ = (
        Index("idx_eod_field_correction_slot", "instrument_id", "trade_date"),
        Index("idx_eod_field_correction_run", "run_id"),
    )

    correction_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id", ondelete="CASCADE"),
        nullable=False,
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    replaced_source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    before: Mapped[dict] = mapped_column(JSONB, nullable=False)
    after: Mapped[dict] = mapped_column(JSONB, nullable=False)
    archive_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("exchange_report_archive.archive_id", ondelete="RESTRICT"),
        nullable=False,
    )
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PanelPartition(Base):
    """Index of canonical panel objects: one table's data date per row.

    The values themselves are Parquet objects in the canonical bucket, laid
    out by the panel dictionary.  A row exists for every date a delivery
    covered, including a date the provider published without rows; such a
    date names no object.  ``rows_digest`` identifies the date's stored rows,
    so a redelivered window rewrites only the dates whose content changed.
    """

    __tablename__ = "panel_partition"
    __table_args__ = (
        CheckConstraint(
            "table_name ~ '^[a-z][a-z0-9_]{0,63}$'",
            name="panel_partition_table_key_safe",
        ),
        CheckConstraint("row_count >= 0", name="panel_partition_row_count_non_negative"),
        CheckConstraint(
            "rows_digest ~ '^[0-9a-f]{64}$' AND source_rows_sha256 ~ '^[0-9a-f]{64}$' "
            "AND source_raw_sha256 ~ '^[0-9a-f]{64}$' AND layout_sha256 ~ '^[0-9a-f]{64}$' "
            "AND mapping_sha256 ~ '^[0-9a-f]{64}$'",
            name="panel_partition_sha256",
        ),
        CheckConstraint(
            "(row_count = 0 AND object_layout IS NULL AND object_key IS NULL "
            "AND object_etag IS NULL) OR (row_count >= 1 AND object_layout IS NOT NULL "
            "AND object_layout IN ('day', 'month') AND object_key IS NOT NULL "
            "AND object_key <> '' AND object_etag IS NOT NULL AND object_etag <> '')",
            name="panel_partition_object_matches_rows",
        ),
        Index("idx_panel_partition_dataset_date", "dataset_key", "data_date"),
    )

    dataset_key: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"),
        primary_key=True,
    )
    table_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Exchange-local date the values are for.
    data_date: Mapped[date] = mapped_column(Date, primary_key=True)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    rows_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    layout_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # The dictionary mapping the producer applied to build this date's rows.
    mapping_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # What this date was built from: the list of provider files, the delivered
    # rows object mapped from them, when it was fetched and when the provider
    # published it.  An older fetch never replaces a newer one.
    source_raw_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_rows_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    object_layout: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    object_key: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    object_etag: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class CorporateAction(Base):
    """
    Corporate actions such as splits and dividends.

    ``action_type`` is one of ``split``, ``cash_dividend`` and
    ``special_cash_dividend``; a split's kind is the updatable ``action_subtype``,
    so a provider retyping an event keeps its row. ``ratio`` is shares after per
    share before (a ten-for-one split is 10, a one-for-ten merge 0.1).
    ``withdrawn_at`` marks an event its source no longer lists; it is kept, not
    deleted, and takes no part in checks until the source lists it again.
    """

    __tablename__ = "corporate_action"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id", "action_type", "ex_date", name="uq_ca_instrument_action_date"
        ),
        Index("idx_ca_action", "action_type"),
        Index("idx_ca_ex_date", "ex_date"),
    )

    action_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id"),
        nullable=False,
    )
    action_type: Mapped[str] = mapped_column(String(50), nullable=False)
    ex_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    record_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    pay_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    ratio: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    cash_amount: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    currency: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    action_subtype: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    split_numerator: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    split_denominator: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    declaration_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    first_seen_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    withdrawn_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    extra: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1000, server_default=text("1000")
    )
    source_fetched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    asof_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    instrument: Mapped["Instrument"] = relationship(back_populates="corporate_actions")


class CorporateActionPublication(Base):
    """The stored fetch of one calendar table on one data date.

    Delivery evidence for the table's plan member, and the window the source's
    events were last replaced for.
    """

    __tablename__ = "corporate_action_publication"
    __table_args__ = (
        UniqueConstraint("table_name", "trade_date", name="uq_corporate_action_publication"),
        CheckConstraint("table_name IN ('splits', 'dividends')", name="table_name"),
        CheckConstraint("row_count >= 0", name="rows"),
        CheckConstraint("window_start <= window_end", name="window"),
        CheckConstraint(
            "source_raw_sha256 ~ '^[0-9a-f]{64}$' AND rows_sha256 ~ '^[0-9a-f]{64}$'",
            name="sha256",
        ),
        Index("idx_corporate_action_publication_run", "run_id"),
    )

    publication_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    table_name: Mapped[str] = mapped_column(String(10), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    window_start: Mapped[date] = mapped_column(Date, nullable=False)
    window_end: Mapped[date] = mapped_column(Date, nullable=False)
    dataset_key: Mapped[str] = mapped_column(String(50), nullable=False)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    source_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_raw_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    rows_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class EODSplitRestoration(Base):
    """How a daily bar adjusted for a later split was restored and verified.

    One row per write whose values are the provider's split-unadjusted ones: the
    cumulative ratio of the effective splits between the bar's date and the fetch,
    the events behind it, the anchor the values agreed with, and the incoming
    adjusted values. A bar whose ``run_id`` matches is trusted as an anchor.
    """

    __tablename__ = "eod_split_restoration"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id", "trade_date", "run_id", name="uq_eod_split_restoration_run"
        ),
        CheckConstraint("ratio > 0", name="ratio"),
        CheckConstraint(
            "volume_basis IN ('agree', 'bulk', 'unadjusted', 'none')", name="volume_basis"
        ),
        Index("idx_eod_split_restoration_bar", "instrument_id", "trade_date"),
    )

    restoration_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id", ondelete="CASCADE"),
        nullable=False,
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="CASCADE"),
        nullable=False,
    )
    ratio: Mapped[Decimal] = mapped_column(NUMERIC(30, 12), nullable=False)
    action_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    anchor: Mapped[dict] = mapped_column(JSONB, nullable=False)
    volume_basis: Mapped[str] = mapped_column(String(20), nullable=False)
    adjusted: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class MarketDataEODFlag(Base):
    """A stored daily bar that may be wrong, kept and marked instead of deleted.

    ``split_unverified``: a later effective split may have adjusted the bar and no
    verified unadjusted value replaced it. ``price_jump``: the close moved past the
    jump threshold from the previous bar with no effective split to explain it. A
    write that passes the split checks resolves the date's open flags.
    """

    __tablename__ = "market_data_eod_flag"
    __table_args__ = (
        CheckConstraint(
            "reason IN ('split_unverified', 'price_jump', 'hkex_unverified')", name="reason"
        ),
        CheckConstraint(
            "resolved_at IS NULL OR resolved_at >= created_at", name="resolved_after_created"
        ),
        Index(
            "uq_market_data_eod_flag_open",
            "instrument_id",
            "trade_date",
            "reason",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )

    flag_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id", ondelete="CASCADE"),
        nullable=False,
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(String(30), nullable=False)
    evidence: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )


class ETFDetails(Base):
    """ETF-specific instrument metadata."""

    __tablename__ = "etf_details"

    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id", ondelete="CASCADE"),
        primary_key=True,
    )
    tracking_index: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    expense_ratio: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(10, 6), nullable=True)
    issuer: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    instrument: Mapped["Instrument"] = relationship(back_populates="etf_details")


class BondDetails(Base):
    """Bond-specific instrument metadata."""

    __tablename__ = "bond_details"
    __table_args__ = (
        Index("idx_bond_maturity", "maturity_date"),
        Index("idx_bond_issuer", "issuer"),
    )

    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id", ondelete="CASCADE"),
        primary_key=True,
    )
    issuer: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    coupon: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(10, 6), nullable=True)
    maturity_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    rating: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    face_value: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 4), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    instrument: Mapped["Instrument"] = relationship(back_populates="bond_details")


class BondEOD(Base):
    """Daily bond pricing and yield data."""

    __tablename__ = "bond_eod"
    __table_args__ = (
        UniqueConstraint("instrument_id", "trade_date", name="uq_bond_eod"),
        Index("idx_bond_eod_date", "trade_date"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id"),
        nullable=False,
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    yield_to_maturity: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    clean_price: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    dirty_price: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    duration: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    asof_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    instrument: Mapped["Instrument"] = relationship(back_populates="bond_eod")


class MacroSeries(Base):
    """
    Macro series metadata.
    """

    __tablename__ = "macro_series"
    __table_args__ = (
        CheckConstraint(
            f"market IS NULL OR {sql_market_check('market')}",
            name="macro_series_market_valid",
        ),
        UniqueConstraint("source_code", name="uq_macro_series_source_code"),
        Index("idx_macro_market", "market"),
        Index("idx_macro_source_code", "source_code"),
    )

    series_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    unit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    frequency: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    market: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    source_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    observations: Mapped[list["MacroObservation"]] = relationship(back_populates="series")


class MacroObservation(Base):
    """
    Macro series observations.
    """

    __tablename__ = "macro_observation"
    __table_args__ = (
        UniqueConstraint("series_id", "obs_date", name="uq_macro_observation"),
        Index("idx_macro_obs_date", "obs_date"),
        Index("idx_macro_obs_series", "series_id"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    series_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("macro_series.series_id"),
        nullable=False,
    )
    obs_date: Mapped[date] = mapped_column(Date, nullable=False)
    value: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1000, server_default=text("1000")
    )
    source_fetched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    asof_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    series: Mapped["MacroSeries"] = relationship(back_populates="observations")


class RollRule(Base):
    """
    Roll rule definition for futures continuous series.
    """

    __tablename__ = "roll_rule"
    __table_args__ = (UniqueConstraint("name", name="uq_roll_rule"),)

    rule_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    config: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    continuous_eod: Mapped[list["FuturesContinuousEOD"]] = relationship(back_populates="roll_rule")


class FuturesContract(Base):
    """
    Futures contract metadata.
    """

    __tablename__ = "futures_contract"
    __table_args__ = (
        UniqueConstraint("instrument_id", "contract_code", name="uq_futures_contract"),
    )

    contract_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id"),
        nullable=False,
    )
    contract_code: Mapped[str] = mapped_column(String(50), nullable=False)
    contract_month: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # FinDB records no expiry date (#733); migration 7f2aee5ed129 dropped the column.
    currency: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    extra: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1000, server_default=text("1000")
    )
    source_fetched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    asof_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    instrument: Mapped["Instrument"] = relationship(back_populates="futures_contracts")
    eod_data: Mapped[list["FuturesContractEOD"]] = relationship(back_populates="contract")


class FuturesContractEOD(Base):
    """Actual expiry daily quote, keyed by TAIFEX trade date and session."""

    __tablename__ = "futures_contract_eod"
    __table_args__ = (
        UniqueConstraint(
            "contract_id", "trade_date", "session", name="uq_futures_contract_eod_slot"
        ),
        CheckConstraint(
            "session IN ('regular', 'after_hours')", name="futures_contract_eod_session_valid"
        ),
        CheckConstraint(
            "volume IS NULL OR volume >= 0", name="futures_contract_eod_volume_nonnegative"
        ),
        CheckConstraint(
            "open_interest IS NULL OR open_interest >= 0",
            name="futures_contract_eod_oi_nonnegative",
        ),
        CheckConstraint("open IS NULL OR open >= 0", name="futures_contract_eod_open_nonnegative"),
        CheckConstraint("high IS NULL OR high >= 0", name="futures_contract_eod_high_nonnegative"),
        CheckConstraint("low IS NULL OR low >= 0", name="futures_contract_eod_low_nonnegative"),
        CheckConstraint(
            "close IS NULL OR close >= 0", name="futures_contract_eod_close_nonnegative"
        ),
        CheckConstraint(
            "settlement_price IS NULL OR settlement_price >= 0",
            name="futures_contract_eod_settlement_nonnegative",
        ),
        CheckConstraint(
            "high IS NULL OR low IS NULL OR high >= low", name="futures_contract_eod_bounds_valid"
        ),
        Index("idx_futures_contract_eod_date", "trade_date", "session"),
        Index("idx_futures_contract_eod_instrument", "instrument_id", "trade_date"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("instruments.instrument_id"), nullable=False
    )
    contract_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("futures_contract.contract_id"), nullable=False
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    session: Mapped[str] = mapped_column(String(20), nullable=False)
    open: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    high: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    low: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    close: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    volume: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    settlement_price: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    open_interest: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=1000)
    source_fetched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    asof_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("ingestion_run.run_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    instrument: Mapped["Instrument"] = relationship(back_populates="futures_eod")
    contract: Mapped["FuturesContract"] = relationship(back_populates="eod_data")


class FuturesContinuousEOD(Base):
    """
    Continuous futures EOD data.
    """

    __tablename__ = "futures_continuous_eod"
    __table_args__ = (
        UniqueConstraint("instrument_id", "trade_date", name="uq_futures_cont_eod"),
        Index("idx_fut_cont_date", "trade_date"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id"),
        nullable=False,
    )
    roll_rule_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("roll_rule.rule_id"),
        nullable=True,
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    open: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    high: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    low: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    close: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    volume: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    turnover: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 4), nullable=True)
    open_interest: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    active_contract_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    roll_adjustment: Mapped[Optional[Decimal]] = mapped_column(NUMERIC(20, 8), nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1000, server_default=text("1000")
    )
    source_fetched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    asof_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    instrument: Mapped["Instrument"] = relationship(back_populates="futures_continuous_eod")
    roll_rule: Mapped[Optional["RollRule"]] = relationship(back_populates="continuous_eod")
