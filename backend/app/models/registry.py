"""
System registry and tracking models.
"""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import (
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
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, NUMERIC
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.utils import utc_now, uuid7
from app.vocabulary import sql_asset_class_check, sql_market_check


class DatasetRegistry(Base):
    """
    Dataset configuration registry.
    Stores metadata and configuration for each data feed.
    """

    __tablename__ = "dataset_registry"
    __table_args__ = (
        CheckConstraint(
            sql_asset_class_check("asset_class"),
            name="dataset_registry_asset_class_valid",
        ),
        CheckConstraint(
            sql_market_check("market"),
            name="dataset_registry_market_valid",
        ),
    )

    dataset_key: Mapped[str] = mapped_column(String(50), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    asset_class: Mapped[str] = mapped_column(String(20), nullable=False)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    frequency: Mapped[str] = mapped_column(String(20), default="daily")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    config: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    # Relationships
    ingestion_runs: Mapped[list["IngestionRun"]] = relationship(back_populates="dataset")
    scheduler_datasets: Mapped[list["SchedulerDataset"]] = relationship(back_populates="dataset")


class FullMarketEnvironment(Base):
    """Environment lock row shared by start, plan and HK cutover."""

    __tablename__ = "full_market_environment"
    environment: Mapped[str] = mapped_column(String(20), primary_key=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class FullMarketEnrollment(Base):
    """Management-enrolled immutable provider capability and installation evidence."""

    __tablename__ = "full_market_enrollment"
    enrollment_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    source_client_id: Mapped[UUID] = mapped_column(
        ForeignKey("source_client.client_id"), nullable=False
    )
    runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    declaration_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    declaration: Mapped[dict] = mapped_column(JSONB, nullable=False)
    installation_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reported_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    __table_args__ = (
        Index("idx_full_market_enrollment_identity", "environment", "provider", "created_at"),
    )


class FullMarketAdmission(Base):
    """One immutable stopped-to-running scope, including its admission proof."""

    __tablename__ = "full_market_admission"
    admission_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    scheduler_key: Mapped[str] = mapped_column(
        ForeignKey("scheduler_control.scheduler_key"), nullable=False
    )
    control_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    enrollment_id: Mapped[Optional[UUID]] = mapped_column(
        ForeignKey("full_market_enrollment.enrollment_id"), nullable=True
    )
    capacity: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    __table_args__ = (
        UniqueConstraint(
            "scheduler_key", "control_revision", name="uq_full_market_admission_revision"
        ),
    )


class FullMarketAdmissionFeed(Base):
    __tablename__ = "full_market_admission_feed"
    admission_id: Mapped[UUID] = mapped_column(
        ForeignKey("full_market_admission.admission_id"), primary_key=True
    )
    dataset_key: Mapped[str] = mapped_column(
        ForeignKey("dataset_registry.dataset_key"), primary_key=True
    )
    baseline_id: Mapped[UUID] = mapped_column(
        ForeignKey("universe_release.release_id"), nullable=False
    )
    calendar_revision_id: Mapped[Optional[UUID]] = mapped_column(
        ForeignKey("calendar_year_revision.id"), nullable=True
    )


class FullMarketDatasetState(Base):
    __tablename__ = "full_market_dataset_state"
    execution_profile: Mapped[str] = mapped_column(
        String(20), primary_key=True, default="full_market", server_default="full_market"
    )
    __table_args__ = (
        CheckConstraint("execution_profile = 'full_market'", name="dataset_state_profile"),
    )
    dataset_key: Mapped[str] = mapped_column(
        ForeignKey("dataset_registry.dataset_key"), primary_key=True
    )
    first_start_date: Mapped[date] = mapped_column(Date, nullable=False)


class UniverseRelease(Base):
    """Immutable submitted provider membership; publication is Admin-governed."""

    __tablename__ = "universe_release"
    __table_args__ = (
        UniqueConstraint(
            "dataset_key",
            "provider",
            "effective_date",
            "member_sha256",
            name="uq_universe_release_submission",
        ),
        Index(
            "idx_universe_release_semantic",
            "dataset_key",
            "provider",
            "effective_date",
            "semantic_member_sha256",
        ),
        CheckConstraint(
            "status IN ('candidate', 'published')", name="universe_release_status_valid"
        ),
        CheckConstraint(
            "member_count >= 1 AND member_count <= 100000", name="universe_release_count_bounded"
        ),
        CheckConstraint(
            "semantic_member_sha256 ~ '^[0-9a-f]{64}$'",
            name="universe_release_semantic_digest_valid",
        ),
        Index("idx_universe_release_scope", "dataset_key", "provider", "status", "effective_date"),
    )

    release_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    dataset_key: Mapped[str] = mapped_column(
        String(50), ForeignKey("dataset_registry.dataset_key"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence: Mapped[list[dict]] = mapped_column(JSONB, nullable=False)
    member_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    semantic_member_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    change_count: Mapped[int] = mapped_column(Integer, nullable=False)
    change_ratio: Mapped[Decimal] = mapped_column(NUMERIC(12, 8), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="candidate")
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    approval_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    members: Mapped[list["UniverseMember"]] = relationship(
        back_populates="release", order_by="UniverseMember.member_key"
    )


class UniverseMember(Base):
    __tablename__ = "universe_member"
    __table_args__ = (
        UniqueConstraint("release_id", "member_key", name="uq_universe_member_key"),
        Index("idx_universe_member_symbol", "symbol"),
    )

    member_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    release_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("universe_release.release_id", ondelete="RESTRICT"),
        nullable=False,
    )
    member_key: Mapped[str] = mapped_column(String(150), nullable=False)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_symbol: Mapped[str] = mapped_column(String(100), nullable=False)
    exchange: Mapped[str] = mapped_column(String(30), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(20), nullable=False)
    classification: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    contract_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    product_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    contract_month: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    session: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    mapping_status: Mapped[str] = mapped_column(String(10), nullable=False)
    raw_evidence_ref: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)

    release: Mapped["UniverseRelease"] = relationship(back_populates="members")


class UniverseMemberListing(Base):
    """Exchange listing date a member's official source stated; no row means listed.

    Kept beside ``universe_member`` so members without a listing date store and
    hash exactly as before.
    """

    __tablename__ = "universe_member_listing"

    member_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("universe_member.member_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    listed_date: Mapped[date] = mapped_column(Date, nullable=False)


class UniverseMemberName(Base):
    """The security name a member's official list gives it (#919).

    Kept beside ``universe_member`` like the listing date, and never part of a
    release's digest or change count: a name alone is not a membership change, and
    releases submitted before names existed hash exactly as before. Names let two
    releases be compared for a listing that only changed its symbol.
    """

    __tablename__ = "universe_member_name"

    member_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("universe_member.member_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)


class UniverseSupplement(Base):
    """Provider catalogue symbols outside the official list, observed with one refresh.

    The list measures gaps; these symbols are requested too, and a served row is
    written as unlisted data, never counted toward expected. Kept apart from
    releases so a catalogue change never creates a release or moves its digest.
    """

    __tablename__ = "universe_supplement"
    __table_args__ = (
        UniqueConstraint(
            "dataset_key",
            "provider",
            "effective_date",
            "member_sha256",
            name="uq_universe_supplement_observation",
        ),
    )

    supplement_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    dataset_key: Mapped[str] = mapped_column(
        String(50), ForeignKey("dataset_registry.dataset_key"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    member_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # Member-shaped rows: symbol, provider_symbol, exchange, currency, asset_class, classification.
    members: Mapped[list[dict]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DailyDeliveryPlan(Base):
    """A frozen expected member set for one provider, dataset, and exchange date."""

    __tablename__ = "daily_delivery_plan"
    __table_args__ = (
        UniqueConstraint(
            "dataset_key",
            "provider",
            "trade_date",
            "execution_profile",
            name="uq_daily_delivery_plan_scope_date",
        ),
        CheckConstraint("execution_profile = 'full_market'", name="delivery_plan_profile"),
        Index("idx_daily_delivery_plan_deadline", "deadline_at", "dataset_key"),
    )

    plan_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    dataset_key: Mapped[str] = mapped_column(
        String(50), ForeignKey("dataset_registry.dataset_key"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    release_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("universe_release.release_id"), nullable=False
    )
    # The catalogue supplement frozen with the plan; its served rows are unlisted data.
    supplement_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("universe_supplement.supplement_id"),
        nullable=True,
    )
    execution_profile: Mapped[str] = mapped_column(
        String(20), nullable=False, default="full_market", server_default="full_market"
    )
    activation_cutoff: Mapped[date] = mapped_column(Date, nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    member_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    release: Mapped["UniverseRelease"] = relationship()
    parts: Mapped[list["DailyDeliveryPart"]] = relationship(
        back_populates="plan", order_by="DailyDeliveryPart.part_number"
    )


class DailyDeliveryPlanSummary(Base):
    """Transactionally maintained completeness projection; GET never rebuilds it."""

    __tablename__ = "daily_delivery_plan_summary"
    __table_args__ = (
        CheckConstraint(
            "expected_count >= 0 AND data_count >= 0 AND no_data_count >= 0 "
            "AND missing_count >= 0 AND blocked_count >= 0 AND unavailable_count >= 0 AND "
            "expected_count = data_count + no_data_count + missing_count + blocked_count "
            "+ unavailable_count",
            name="delivery_plan_summary_counts",
        ),
    )

    plan_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("daily_delivery_plan.plan_id", ondelete="CASCADE"),
        primary_key=True,
    )
    expected_count: Mapped[int] = mapped_column(Integer, nullable=False)
    data_count: Mapped[int] = mapped_column(Integer, nullable=False)
    no_data_count: Mapped[int] = mapped_column(Integer, nullable=False)
    missing_count: Mapped[int] = mapped_column(Integer, nullable=False)
    blocked_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # Known cases the provider cannot serve (no provider mapping); neither blocked
    # nor missing, and a plan is complete without them.
    unavailable_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Served symbols outside the frozen list that were written; never in expected.
    unlisted_data_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    latest_run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    latest_run_created_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_fetched_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_failure_code: Mapped[Optional[str]] = mapped_column(String(50))
    policy_outcome: Mapped[Optional[str]] = mapped_column(String(20))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Small monitor projection for Admin polling. Never contains member lists.
    hk_t3: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True))
    # Equal to updated_at only when the same writer also maintained the part
    # counts; any other writer (e.g. a rolled-back release) forces a full refresh.
    parts_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class DailyExecutionDecision(Base):
    """Immutable Source decision; a date is either planned or skipped, never both."""

    __tablename__ = "daily_execution_decision"
    dataset_key: Mapped[str] = mapped_column(
        ForeignKey("dataset_registry.dataset_key"), primary_key=True
    )
    provider: Mapped[str] = mapped_column(String(50), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    execution_profile: Mapped[str] = mapped_column(String(20), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    plan_id: Mapped[Optional[UUID]] = mapped_column(
        ForeignKey("daily_delivery_plan.plan_id"), nullable=True, unique=True
    )
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    __table_args__ = (
        CheckConstraint("execution_profile = 'full_market'", name="decision_profile"),
        CheckConstraint(
            "(kind='planned' AND plan_id IS NOT NULL) OR "
            "(kind='skipped_calendar' AND plan_id IS NULL)",
            name="decision_kind_plan",
        ),
    )


class DailyDeliveryPart(Base):
    __tablename__ = "daily_delivery_part"
    __table_args__ = (
        UniqueConstraint("plan_id", "part_number", name="uq_daily_delivery_part_number"),
        UniqueConstraint("work_item_id", name="uq_daily_delivery_part_work_item"),
        CheckConstraint(
            "num_nulls(data_count, no_data_count, missing_count, blocked_count, "
            "unavailable_count, mapping_gap_count) IN (0, 6) "
            "AND (data_count IS NULL OR (data_count >= 0 AND no_data_count >= 0 "
            "AND missing_count >= 0 AND blocked_count >= 0 AND unavailable_count >= 0 "
            "AND mapping_gap_count >= 0 AND mapping_gap_count <= unavailable_count AND "
            "expected_count = data_count + no_data_count + missing_count + blocked_count "
            "+ unavailable_count))",
            name="delivery_part_summary_counts",
        ),
    )

    part_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    plan_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("daily_delivery_plan.plan_id"), nullable=False
    )
    part_number: Mapped[int] = mapped_column(Integer, nullable=False)
    work_item_id: Mapped[str] = mapped_column(String(100), nullable=False)
    member_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # Part share of the plan summary, so a write reclassifies only its part;
    # NULL until a full refresh initializes the plan.
    data_count: Mapped[Optional[int]] = mapped_column(Integer)
    no_data_count: Mapped[Optional[int]] = mapped_column(Integer)
    missing_count: Mapped[Optional[int]] = mapped_column(Integer)
    blocked_count: Mapped[Optional[int]] = mapped_column(Integer)
    unavailable_count: Mapped[Optional[int]] = mapped_column(Integer)
    # Unavailable members whose provider mapping is missing.
    mapping_gap_count: Mapped[Optional[int]] = mapped_column(Integer)

    plan: Mapped["DailyDeliveryPlan"] = relationship(back_populates="parts")
    members: Mapped[list["DailyDeliveryMember"]] = relationship(
        back_populates="part", order_by="DailyDeliveryMember.member_key"
    )


class DailyDeliveryMember(Base):
    __tablename__ = "daily_delivery_member"
    __table_args__ = (
        UniqueConstraint("plan_id", "member_key", name="uq_daily_delivery_member_key"),
        Index("idx_daily_delivery_member_part", "part_id"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('no_data', 'blocked')",
            name="daily_delivery_member_outcome_valid",
        ),
    )

    member_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    plan_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("daily_delivery_plan.plan_id"), nullable=False
    )
    part_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("daily_delivery_part.part_id"), nullable=False
    )
    member_key: Mapped[str] = mapped_column(String(150), nullable=False)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_symbol: Mapped[str] = mapped_column(String(100), nullable=False)
    product_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    contract_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    session: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    mapping_status: Mapped[str] = mapped_column(String(10), nullable=False)
    outcome: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    outcome_reason: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    outcome_evidence: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    outcome_history: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list)
    outcome_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    part: Mapped["DailyDeliveryPart"] = relationship(back_populates="members")


class SchedulerControl(Base):
    """Durable desired/observed state for a provider-owned scheduler.

    Dataset scope is represented only by the related ``SchedulerDataset``
    associations.  The former JSON projection is intentionally not mapped by
    the current ORM.
    """

    __tablename__ = "scheduler_control"
    __table_args__ = (
        CheckConstraint("execution_profile = 'full_market'", name="scheduler_control_profile"),
        CheckConstraint(
            "length(trim(scheduler_key)) > 0",
            name="scheduler_key_nonempty",
        ),
        CheckConstraint(
            "length(trim(provider)) > 0",
            name="provider_nonempty",
        ),
        CheckConstraint(
            "length(trim(slot_id)) > 0",
            name="slot_id_nonempty",
        ),
        CheckConstraint(
            "slot_id IN ("
            "'western_markets_window', "
            "'global_markets_window', "
            "'taiwan_market_window', "
            "'asia_pacific_markets_window'"
            ")",
            name="slot_id_canonical",
        ),
        CheckConstraint(
            "length(trim(timezone)) > 0",
            name="timezone_nonempty",
        ),
        CheckConstraint(
            "desired_state IN ('running', 'stopped')",
            name="desired_state_valid",
        ),
        CheckConstraint(
            "observed_state IN ('running', 'stopped')",
            name="observed_state_valid",
        ),
        CheckConstraint(
            "revision >= 1",
            name="revision_positive",
        ),
        Index("idx_scheduler_control_provider", "provider"),
        Index("idx_scheduler_control_state", "desired_state", "observed_state"),
        Index("idx_scheduler_control_heartbeat", "last_heartbeat_at"),
    )

    scheduler_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    execution_profile: Mapped[str] = mapped_column(
        String(20), nullable=False, default="full_market", server_default="full_market"
    )
    # ``slot_id``, ``scheduled_local_time`` and ``timezone`` are the durable
    # scheduler definition.  Runtime code must provide a canonical slot ID.
    slot_id: Mapped[str] = mapped_column(String(50), nullable=False)
    scheduled_local_time: Mapped[time] = mapped_column(Time(), nullable=False, default=time(0, 0))
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    desired_state: Mapped[str] = mapped_column(String(20), nullable=False, default="stopped")
    observed_state: Mapped[str] = mapped_column(String(20), nullable=False, default="stopped")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_cycle_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_cycle_completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    scheduler_datasets: Mapped[list["SchedulerDataset"]] = relationship(
        back_populates="scheduler",
        cascade="all, delete-orphan",
        order_by="SchedulerDataset.dataset_key",
    )
    lanes: Mapped[list["SchedulerControlLane"]] = relationship(
        back_populates="scheduler",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="SchedulerControlLane.lane",
    )


class SchedulerControlLane(Base):
    """The latest poll report of one non-default lane's consumer.

    Every lane of a provider shares the scheduler control; the default lane's
    consumer reports on the control row itself, each other lane here, so the
    consumers never overwrite each other's heartbeat.
    """

    __tablename__ = "scheduler_control_lane"
    __table_args__ = (
        CheckConstraint("lane ~ '^[a-z][a-z0-9_]{0,29}$' AND lane <> 'default'", name="lane_valid"),
        CheckConstraint("observed_state IN ('running', 'stopped')", name="observed_state_valid"),
    )

    scheduler_key: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("scheduler_control.scheduler_key", ondelete="CASCADE"),
        primary_key=True,
    )
    lane: Mapped[str] = mapped_column(String(30), primary_key=True)
    observed_state: Mapped[str] = mapped_column(String(20), nullable=False)
    last_heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_cycle_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_cycle_completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    scheduler: Mapped["SchedulerControl"] = relationship(back_populates="lanes")


class SchedulerDataset(Base):
    """Authoritative scheduler-to-dataset scope association."""

    __tablename__ = "scheduler_dataset"
    __table_args__ = (Index("idx_scheduler_dataset_dataset", "dataset_key"),)

    scheduler_key: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("scheduler_control.scheduler_key", ondelete="CASCADE"),
        primary_key=True,
    )
    dataset_key: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"),
        primary_key=True,
    )

    scheduler: Mapped["SchedulerControl"] = relationship(back_populates="scheduler_datasets")
    dataset: Mapped["DatasetRegistry"] = relationship(back_populates="scheduler_datasets")


class TWMinuteUniverseRelease(Base):
    """Versioned maintained TW minute universe; members are never deleted."""

    __tablename__ = "tw_minute_universe_release"
    __table_args__ = (
        UniqueConstraint(
            "dataset_key", "effective_date", "version", name="uq_tw_minute_universe_release"
        ),
        CheckConstraint(
            "status IN ('candidate', 'published', 'superseded')",
            name="tw_minute_universe_release_status_valid",
        ),
        CheckConstraint(
            "change_ratio >= 0 AND change_ratio <= 1", name="tw_minute_universe_change_ratio"
        ),
        CheckConstraint("version >= 1", name="tw_minute_universe_version_positive"),
        CheckConstraint(
            "previous_member_count IS NULL OR previous_member_count >= 0",
            name="tw_minute_universe_previous_count_nonnegative",
        ),
        CheckConstraint("member_count >= 0", name="tw_minute_universe_member_count_nonnegative"),
        CheckConstraint(
            "member_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_universe_member_checksum_valid",
        ),
        CheckConstraint("change_count >= 0", name="tw_minute_universe_change_count_nonnegative"),
        CheckConstraint(
            "change_count_threshold = 20", name="tw_minute_universe_count_threshold_fixed"
        ),
        CheckConstraint(
            "change_ratio_threshold = 0.02", name="tw_minute_universe_ratio_threshold_fixed"
        ),
        CheckConstraint(
            "status != 'published' OR COALESCE("
            "jsonb_typeof(shioaji_eligibility_snapshot) = 'object' "
            "AND shioaji_eligibility_snapshot <> '{}'::jsonb "
            "AND shioaji_eligibility_snapshot->>'source' = 'shioaji' "
            "AND shioaji_eligibility_snapshot ? 'eligibility' "
            "AND jsonb_typeof(shioaji_eligibility_snapshot->'eligibility') IN ('array', 'object') "
            "AND shioaji_eligibility_snapshot->'eligibility' NOT IN ('[]'::jsonb, '{}'::jsonb) "
            "AND jsonb_typeof(official_membership_snapshot) = 'object' "
            "AND official_membership_snapshot <> '{}'::jsonb "
            "AND official_membership_snapshot->>'source' IN ('twse', 'tpex', 'twse_tpex') "
            "AND official_membership_snapshot ? 'membership' "
            "AND official_membership_snapshot ? 'classification' "
            "AND jsonb_typeof(official_membership_snapshot->'membership') IN ('array', 'object') "
            "AND official_membership_snapshot->'membership' NOT IN ('[]'::jsonb, '{}'::jsonb) "
            "AND jsonb_typeof(official_membership_snapshot->'classification') IN ('array', 'object') "
            "AND official_membership_snapshot->'classification' NOT IN ('[]'::jsonb, '{}'::jsonb) "
            "AND shioaji_eligibility_checksum ~ '^[0-9a-f]{64}$' "
            "AND official_membership_checksum ~ '^[0-9a-f]{64}$' "
            "AND shioaji_eligibility_checksum <> official_membership_checksum "
            "AND jsonb_typeof(change_audit) = 'object' AND change_audit <> '{}'::jsonb "
            "AND change_audit ? 'decision' AND change_audit ? 'differences' "
            "AND published_at IS NOT NULL, FALSE)",
            name="tw_minute_universe_published_evidence",
        ),
        CheckConstraint(
            "status != 'published' OR (change_count <= 20 AND change_ratio <= 0.02)",
            name="tw_minute_universe_published_within_thresholds",
        ),
        Index("idx_tw_minute_universe_release_lookup", "dataset_key", "effective_date", "status"),
    )

    release_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    dataset_key: Mapped[str] = mapped_column(
        String(50), ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"), nullable=False
    )
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="candidate")
    shioaji_eligibility_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    shioaji_eligibility_checksum: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    official_membership_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    official_membership_checksum: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    member_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    previous_member_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    change_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    change_ratio: Mapped[Decimal] = mapped_column(NUMERIC(8, 6), nullable=False, default=0)
    change_count_threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    change_ratio_threshold: Mapped[Decimal] = mapped_column(
        NUMERIC(8, 6), nullable=False, default=Decimal("0.02")
    )
    change_audit: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    members: Mapped[list["TWMinuteUniverseMember"]] = relationship(back_populates="release")


class TWMinuteUniverseMember(Base):
    """Historical membership closure is represented by ``ended_on``, never deletion."""

    __tablename__ = "tw_minute_universe_member"
    __table_args__ = (
        UniqueConstraint("release_id", "instrument_id", name="uq_tw_minute_universe_member"),
        CheckConstraint(
            "ended_on IS NULL OR ended_on >= started_on", name="tw_minute_member_date_order"
        ),
        Index("idx_tw_minute_universe_member_instrument", "instrument_id", "ended_on"),
    )

    member_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    release_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tw_minute_universe_release.release_id", ondelete="RESTRICT"),
        nullable=False,
    )
    instrument_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id", ondelete="RESTRICT"),
        nullable=False,
    )
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    started_on: Mapped[date] = mapped_column(Date, nullable=False)
    ended_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    source_symbol: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )

    release: Mapped["TWMinuteUniverseRelease"] = relationship(back_populates="members")


class TWMinuteDailyUpdate(Base):
    """One durable update control row per environment, market, and local trade date."""

    __tablename__ = "tw_minute_daily_update"
    __table_args__ = (
        UniqueConstraint("environment", "market", "trade_date", name="uq_tw_minute_daily_update"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'blocked', 'skipped_calendar')",
            name="tw_minute_daily_update_status_valid",
        ),
        CheckConstraint("market = 'TW'", name="tw_minute_daily_update_market_tw"),
        Index("idx_tw_minute_daily_update_status", "status", "trade_date"),
    )

    update_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    environment: Mapped[str] = mapped_column(String(30), nullable=False)
    market: Mapped[str] = mapped_column(String(10), nullable=False, default="TW")
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TWMinuteDatasetSnapshot(Base):
    """Deterministic request plan for one dataset, date, and universe release."""

    __tablename__ = "tw_minute_dataset_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "daily_update_id", "dataset_key", name="uq_tw_minute_snapshot_daily_dataset"
        ),
        UniqueConstraint(
            "daily_update_id",
            "dataset_key",
            "trade_date",
            "universe_release_id",
            "symbols_checksum",
            name="uq_tw_minute_snapshot_identity",
        ),
        CheckConstraint(
            "status IN ('planned', 'running', 'completed', 'failed', 'partial')",
            name="tw_minute_snapshot_status_valid",
        ),
        CheckConstraint(
            "sequence_count >= 1 AND expected_rows >= 0 AND received_rows >= 0",
            name="tw_minute_snapshot_counts_nonnegative",
        ),
        Index("idx_tw_minute_snapshot_update", "daily_update_id", "dataset_key"),
    )

    snapshot_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    daily_update_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tw_minute_daily_update.update_id", ondelete="RESTRICT"),
        nullable=False,
    )
    dataset_key: Mapped[str] = mapped_column(
        String(50), ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"), nullable=False
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    universe_release_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tw_minute_universe_release.release_id", ondelete="RESTRICT"),
        nullable=False,
    )
    symbols_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    sequence_count: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    received_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="planned")
    symbol_results: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TWMinuteSnapshotPart(Base):
    """A bounded request sequence and its optional Source API ingestion run."""

    __tablename__ = "tw_minute_snapshot_part"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "sequence", name="uq_tw_minute_snapshot_part_sequence"),
        CheckConstraint("sequence >= 1", name="tw_minute_snapshot_part_sequence_positive"),
        CheckConstraint(
            "request_count >= 0 AND received_rows >= 0",
            name="tw_minute_snapshot_part_counts_nonnegative",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="tw_minute_snapshot_part_status_valid",
        ),
    )

    part_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    snapshot_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tw_minute_dataset_snapshot.snapshot_id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    ingestion_run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    symbols: Mapped[Optional[list[str]]] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    request_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    received_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    result_summary: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class TWMinutePublicationRevision(Base):
    """Immutable publication manifest; service code may later promote one to latest."""

    __tablename__ = "tw_minute_publication_revision"
    __table_args__ = (
        UniqueConstraint("daily_update_id", "revision", name="uq_tw_minute_publication_revision"),
        CheckConstraint(
            "status IN ('completed', 'completed_with_warnings', 'unresolved_gap')",
            name="tw_minute_publication_status_valid",
        ),
        CheckConstraint("revision >= 1", name="tw_minute_publication_revision_positive"),
        CheckConstraint(
            "NOT (is_latest AND status = 'unresolved_gap')",
            name="tw_minute_publication_latest_resolved",
        ),
        CheckConstraint(
            "(status = 'completed_with_warnings' AND warning_kind IS NOT NULL "
            "AND warning_kind = 'expected_no_data') "
            "OR (status != 'completed_with_warnings' AND warning_kind IS NULL)",
            name="tw_minute_publication_warning_kind_coherent",
        ),
        CheckConstraint(
            "status != 'completed_with_warnings' OR COALESCE("
            "jsonb_typeof(manifest) = 'object' "
            "AND jsonb_typeof(manifest->'expected_no_data_symbols') = 'array' "
            "AND jsonb_array_length(manifest->'expected_no_data_symbols') > 0, FALSE)",
            name="tw_minute_publication_warning_manifest_evidence",
        ),
        CheckConstraint(
            "NOT is_latest OR published_at IS NOT NULL",
            name="tw_minute_publication_latest_published",
        ),
        Index(
            "uq_tw_minute_publication_latest",
            "daily_update_id",
            unique=True,
            postgresql_where=text("is_latest"),
        ),
    )

    publication_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid7
    )
    daily_update_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tw_minute_daily_update.update_id", ondelete="RESTRICT"),
        nullable=False,
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    manifest_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    warning_kind: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    is_latest: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class TWMinuteArchiveRelease(Base):
    """Permanent metadata for atomically finalized recorder archive imports."""

    __tablename__ = "tw_minute_archive_release"
    __table_args__ = (
        UniqueConstraint(
            "dataset_key", "source", "manifest_checksum", name="uq_tw_minute_archive_manifest"
        ),
        CheckConstraint("source = 'tw_recorder_archive'", name="tw_minute_archive_source_valid"),
        CheckConstraint(
            "upstream_source = 'shioaji'", name="tw_minute_archive_upstream_source_valid"
        ),
        CheckConstraint(
            "overlap_precedence = 'direct_daily_shioaji'",
            name="tw_minute_archive_overlap_precedence_valid",
        ),
        CheckConstraint(
            "trading_calendar_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_archive_calendar_checksum_valid",
        ),
        CheckConstraint(
            "release_key ~ '^[a-z0-9][a-z0-9._-]*$'",
            name="tw_minute_archive_release_key_valid",
        ),
        CheckConstraint(
            "content_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_archive_content_checksum_valid",
        ),
        CheckConstraint(
            "manifest_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_archive_manifest_checksum_valid",
        ),
        CheckConstraint("coverage_start <= coverage_end", name="tw_minute_archive_coverage_order"),
        CheckConstraint(
            "status IN ('staged', 'finalized', 'failed')", name="tw_minute_archive_status_valid"
        ),
        CheckConstraint(
            "instrument_count >= 1 AND row_count >= 1 AND sequence_count >= 1",
            name="tw_minute_archive_counts_positive",
        ),
        CheckConstraint(
            "(status = 'finalized') = (finalized_at IS NOT NULL)",
            name="tw_minute_archive_finalized_timestamp",
        ),
        CheckConstraint(
            "instruments_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_archive_instruments_checksum_valid",
        ),
        CheckConstraint(
            "trading_dates_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_archive_dates_checksum_valid",
        ),
        CheckConstraint(
            "expected_trading_date_count >= 1 AND covered_trading_date_count >= 1 AND chunk_count >= 1",
            name="tw_minute_archive_manifest_counts_positive",
        ),
    )

    release_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    release_key: Mapped[str] = mapped_column(String(100), nullable=False)
    dataset_key: Mapped[str] = mapped_column(
        String(50), ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(50), nullable=False, default="tw_recorder_archive")
    upstream_source: Mapped[str] = mapped_column(String(50), nullable=False, default="shioaji")
    overlap_precedence: Mapped[str] = mapped_column(
        String(50), nullable=False, default="direct_daily_shioaji"
    )
    trading_calendar_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    instruments_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_dates_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_trading_date_count: Mapped[int] = mapped_column(Integer, nullable=False)
    covered_trading_date_count: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False)
    coverage_start: Mapped[date] = mapped_column(Date, nullable=False)
    coverage_end: Mapped[date] = mapped_column(Date, nullable=False)
    instrument_count: Mapped[int] = mapped_column(Integer, nullable=False)
    row_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sequence_count: Mapped[int] = mapped_column(Integer, nullable=False)
    manifest_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    content_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="staged")
    finalized_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class TWMinuteArchiveChunk(Base):
    """Contiguous monthly archive chunk belonging to one immutable release."""

    __tablename__ = "tw_minute_archive_chunk"
    __table_args__ = (
        UniqueConstraint(
            "release_id",
            "snapshot_sequence",
            "chunk_sequence",
            name="uq_tw_minute_archive_chunk_sequence",
        ),
        CheckConstraint(
            "snapshot_sequence >= 1 AND chunk_sequence >= 1 AND chunk_sequence <= chunk_count",
            name="tw_minute_archive_chunk_sequence_valid",
        ),
        CheckConstraint(
            "instrument_count >= 1", name="tw_minute_archive_chunk_instrument_positive"
        ),
        CheckConstraint(
            "row_count >= 1 AND row_count <= 5000", name="tw_minute_archive_chunk_row_count_range"
        ),
        CheckConstraint(
            "object_size_bytes >= 1", name="tw_minute_archive_chunk_object_size_positive"
        ),
        CheckConstraint(
            "chunk_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_archive_chunk_checksum_valid",
        ),
        CheckConstraint(
            "object_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_archive_chunk_object_checksum_valid",
        ),
        CheckConstraint(
            "instrument_checksum ~ '^[0-9a-f]{64}$'",
            name="tw_minute_archive_chunk_instrument_checksum_valid",
        ),
        CheckConstraint(
            "coverage_start <= coverage_end", name="tw_minute_archive_chunk_coverage_order"
        ),
        CheckConstraint(
            "date_trunc('month', coverage_start::timestamp)::date = coverage_start",
            name="tw_minute_archive_chunk_start_month",
        ),
        CheckConstraint(
            "date_trunc('month', coverage_end::timestamp)::date = coverage_end",
            name="tw_minute_archive_chunk_end_month",
        ),
    )

    chunk_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    release_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tw_minute_archive_release.release_id", ondelete="CASCADE"),
        nullable=False,
    )
    snapshot_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False)
    coverage_start: Mapped[date] = mapped_column(Date, nullable=False)
    coverage_end: Mapped[date] = mapped_column(Date, nullable=False)
    instrument_count: Mapped[int] = mapped_column(Integer, nullable=False)
    instrument_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    row_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chunk_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    object_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    object_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SourceClient(Base):
    """Authenticated data-provider identity for Source API ingestion."""

    __tablename__ = "source_client"
    __table_args__ = (
        UniqueConstraint("key_hash", name="uq_source_client_key_hash"),
        Index("idx_source_client_revoked", "revoked_at"),
    )

    client_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    owner: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_name: Mapped[str] = mapped_column(String(50), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    allowed_datasets: Mapped[Optional[list[str]]] = mapped_column(JSONB, nullable=True)
    rate_limit_requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100, server_default=text("100")
    )
    rate_limit_window: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default=text("60")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rotated_from_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("source_client.client_id"), nullable=True
    )
    usage_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class HistoricalBackfillRequest(Base):
    """Immutable operator-approved provider/date scope for a historical run.

    This is deliberately control-plane data only: provider credentials and
    provider payloads stay in Fetcher and the normal raw-ingest path.
    """

    __tablename__ = "historical_backfill_request"
    __table_args__ = (
        UniqueConstraint("request_key", name="uq_historical_backfill_request_key"),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'partial', 'failed', 'cancelled')",
            name="historical_backfill_request_status_valid",
        ),
        CheckConstraint("start_date <= end_date", name="historical_backfill_request_date_order"),
        Index("idx_historical_backfill_request_provider_status", "provider", "status"),
    )

    request_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    request_key: Mapped[str] = mapped_column(String(100), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    dataset_key: Mapped[str] = mapped_column(
        String(50), ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"), nullable=False
    )
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    universe_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    created_by: Mapped[str] = mapped_column(String(100), nullable=False)
    cancelled_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    failure_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    items: Mapped[list["HistoricalBackfillItem"]] = relationship(
        back_populates="request",
        cascade="all, delete-orphan",
        order_by="HistoricalBackfillItem.trade_date",
    )

    @property
    def granularity(self) -> str:
        """``month`` when each item is one calendar month of an intraday feed (#731)."""
        snapshot = self.universe_snapshot
        return (
            "month"
            if isinstance(snapshot, dict) and snapshot.get("granularity") == "month"
            else "date"
        )


class HistoricalBackfillItem(Base):
    """One immutable open-market date in a serial historical request."""

    __tablename__ = "historical_backfill_item"
    __table_args__ = (
        UniqueConstraint("request_id", "trade_date", name="uq_historical_backfill_item_date"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'partial', 'failed', 'cancelled', 'skipped_calendar', 'skipped_no_members')",
            name="historical_backfill_item_status_valid",
        ),
        Index("idx_historical_backfill_item_claim", "status", "trade_date"),
        Index("idx_historical_backfill_item_lease_expiry", "status", "lease_expires_at"),
    )

    item_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    request_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("historical_backfill_request.request_id", ondelete="CASCADE"),
        nullable=False,
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    calendar_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    result_evidence: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # Served symbols outside the frozen cohort that this date wrote, set at completion.
    unlisted_symbols: Mapped[Optional[list[str]]] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    failure_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    request: Mapped["HistoricalBackfillRequest"] = relationship(back_populates="items")


class IngestionAttempt(Base):
    """Durable audit record for every authenticated canonical ingest attempt."""

    __tablename__ = "ingestion_attempt"
    __table_args__ = (
        CheckConstraint(
            "status IN ('received', 'accepted', 'duplicate', 'rejected', 'aborted')",
            name="ingestion_attempt_status_valid",
        ),
        Index("idx_ingestion_attempt_status_created", "status", "created_at"),
        Index("idx_ingestion_attempt_dataset_created", "dataset_key", "created_at"),
        Index("idx_ingestion_attempt_client_created", "source_client_id", "created_at"),
        Index(
            "idx_ingestion_attempt_idempotency",
            "source_client_id",
            "dataset_key",
            "idempotency_key",
        ),
    )

    attempt_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    source_client_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("source_client.client_id"),
        nullable=True,
    )
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="SET NULL"),
        nullable=True,
    )
    dataset_key: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    schema_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    schema_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    request_key: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    request_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="received")
    http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    failure_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    failure_details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class IngestionRun(Base):
    """
    Ingestion batch run tracking.
    Tracks each data ingestion batch and its status.
    """

    __tablename__ = "ingestion_run"
    __table_args__ = (
        Index("idx_run_dataset", "dataset_key"),
        Index("idx_run_status", "status"),
        Index("idx_run_raw_payload", "raw_payload_id"),
        # Plan reads join runs to their delivery parts; without it each join scans every run.
        Index("idx_run_delivery_part", "delivery_part_id"),
        # Queue health counts retry-exhausted runs every minute.
        Index(
            "idx_run_retry_exhausted",
            "failure_code",
            postgresql_where=text("failure_code = 'RETRY_EXHAUSTED'"),
        ),
        # Provider work claims ask whether a work still has a run in flight; NOT IN
        # cannot use idx_run_status, so without this every claim scanned all runs (#791).
        Index(
            "idx_run_active",
            "run_id",
            postgresql_where=text(
                "status NOT IN ('completed', 'completed_with_errors', 'failed', 'cancelled')"
            ),
        ),
        # The metric publisher counts empty snapshots of the last minutes every five
        # minutes; without this it scanned every run (#725).
        Index(
            "idx_run_empty_snapshot",
            text("COALESCE(completed_at, started_at)"),
            postgresql_where=text("is_rerun IS false AND total_records = 0"),
        ),
        Index(
            "idx_run_minute_sequence_group",
            "dataset_key",
            "source",
            "schema_id",
            "schema_version",
            "batch_data_date",
            "delivery_mode",
            "daily_update_id",
            "snapshot_id",
            "sequence",
            "sequence_count",
            "is_rerun",
        ),
        CheckConstraint(
            "(snapshot_id IS NULL AND daily_update_id IS NULL "
            "AND sequence IS NULL AND sequence_count IS NULL) OR "
            "(delivery_mode = 'sequenced_snapshot' AND snapshot_id IS NOT NULL "
            "AND daily_update_id IS NOT NULL AND sequence IS NOT NULL "
            "AND sequence_count IS NOT NULL)",
            name="minute_identity_coherent",
        ),
        CheckConstraint(
            "sequence IS NULL OR sequence >= 1",
            name="minute_sequence_positive",
        ),
        CheckConstraint(
            "sequence_count IS NULL OR sequence_count >= 1",
            name="minute_sequence_count_positive",
        ),
        CheckConstraint(
            "sequence IS NULL OR sequence_count IS NULL OR sequence <= sequence_count",
            name="minute_sequence_order",
        ),
        CheckConstraint(
            "(coverage_start_date IS NULL AND coverage_end_date IS NULL) OR "
            "(coverage_start_date IS NOT NULL AND coverage_end_date IS NOT NULL)",
            name="coverage_dates_paired",
        ),
        CheckConstraint(
            "coverage_start_date IS NULL OR coverage_start_date <= coverage_end_date",
            name="coverage_date_order",
        ),
        CheckConstraint(
            "delivery_mode IS DISTINCT FROM 'backfill' OR coverage_end_date IS NULL "
            "OR coverage_end_date = batch_data_date",
            name="backfill_coverage_end_matches_batch_date",
        ),
        Index(
            "idx_run_delivery_policy_baseline",
            "dataset_key",
            "source",
            "schema_id",
            "schema_version",
            "status",
            "policy_outcome",
            "delivery_mode",
            "is_rerun",
            "batch_data_date",
        ),
    )

    run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    dataset_key: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("dataset_registry.dataset_key"),
        nullable=False,
    )
    source: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_client_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("source_client.client_id"),
        nullable=True,
    )
    raw_payload_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("raw.market_payload.raw_payload_id", ondelete="SET NULL"),
        nullable=True,
    )
    delivery_part_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("daily_delivery_part.part_id"), nullable=True
    )
    request_key: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    schema_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    schema_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    batch_data_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    delivery_mode: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    coverage_start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    coverage_end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # Minute sequenced snapshots carry durable identity on the run so freshness
    # and missing-delivery monitoring never need to inspect retained raw JSON.
    # New valid minute deliveries populate all four fields; legacy or
    # unrecoverable runs may retain all four as NULL.  Partial identity is
    # rejected by the coherence check below.
    snapshot_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    daily_update_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    sequence: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sequence_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    policy_outcome: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    policy_details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    is_rerun: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    raw_records: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(30), default="pending")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    total_records: Mapped[int] = mapped_column(Integer, default=0)
    success_records: Mapped[int] = mapped_column(Integer, default=0)
    failed_records: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    failure_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    metadata_: Mapped[Optional[dict]] = mapped_column("metadata", JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    # Relationships
    dataset: Mapped["DatasetRegistry"] = relationship(back_populates="ingestion_runs")
    dq_issues: Mapped[list["DQIssue"]] = relationship(back_populates="run")


class MissingDeliveryAlert(Base):
    """Durable, idempotent record of an expected canonical feed not arriving."""

    __tablename__ = "missing_delivery_alert"
    __table_args__ = (
        CheckConstraint("execution_profile = 'full_market'", name="missing_delivery_profile"),
        CheckConstraint(
            "status IN ('open', 'resolved')",
            name="status_valid",
        ),
        UniqueConstraint(
            "dataset_key",
            "source",
            "schema_id",
            "schema_version",
            "expected_data_date",
            "execution_profile",
            name="uq_missing_delivery_identity_date",
        ),
        Index("idx_missing_delivery_status_detected", "status", "first_detected_at"),
        Index("idx_missing_delivery_dataset_source", "dataset_key", "source"),
    )

    alert_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    dataset_key: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("dataset_registry.dataset_key", ondelete="RESTRICT"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    schema_id: Mapped[str] = mapped_column(String(50), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    execution_profile: Mapped[str] = mapped_column(
        String(20), nullable=False, default="full_market", server_default="full_market"
    )
    expected_data_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="open")
    first_detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    last_detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)


class NormalizationJob(Base):
    """Durable normalization control state; RabbitMQ is only the delivery layer."""

    __tablename__ = "normalization_job"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_normalization_job_run"),
        Index("idx_normalization_job_state_available", "status", "available_at"),
        Index("idx_normalization_job_dataset", "dataset_key"),
    )

    job_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="CASCADE"),
        nullable=False,
    )
    dataset_key: Mapped[str] = mapped_column(
        String(50), ForeignKey("dataset_registry.dataset_key"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="queued")
    delivery_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, default=uuid7)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class NormalizationOutbox(Base):
    """Transactional outbox event for publishing a normalization task."""

    __tablename__ = "normalization_outbox"
    __table_args__ = (
        Index("idx_normalization_outbox_pending", "status", "available_at"),
        Index("idx_normalization_outbox_run", "run_id"),
        # The dispatcher's repair reads each queued job's latest publication (#894).
        Index("idx_normalization_outbox_job_delivery", "job_id", "delivery_id"),
        Index(
            "uq_normalization_outbox_active_job",
            "job_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'publishing')"),
        ),
    )

    outbox_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("normalization_job.job_id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id", ondelete="CASCADE"),
        nullable=False,
    )
    delivery_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False, default="normalize_run")
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    claim_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    publish_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class NormalizationWorkerHeartbeat(Base):
    """Last-seen state for an independently running normalization worker."""

    __tablename__ = "normalization_worker_heartbeat"

    worker_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    current_run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DQIssue(Base):
    """
    Data quality issue tracking.
    Records all DQ issues encountered during normalization.
    """

    __tablename__ = "dq_issue"
    __table_args__ = (
        Index("idx_dq_run", "run_id"),
        Index("idx_dq_resolved", "resolved"),
        # Recent blocking issues, counted by the metric publisher every five minutes (#725).
        Index("idx_dq_error_created", "created_at", postgresql_where=text("severity = 'error'")),
        # The day's unexplained US equity jumps, counted by the metric publisher (#606).
        Index(
            "idx_dq_price_jump_created",
            "created_at",
            postgresql_where=text("issue_type = 'PRICE_JUMP_WITHOUT_SPLIT'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingestion_run.run_id"),
        nullable=True,
    )
    instrument_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instruments.instrument_id"),
        nullable=True,
    )
    trade_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    issue_type: Mapped[str] = mapped_column(String(50), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), default="warning")
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    raw_data: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    # Relationships
    run: Mapped[Optional["IngestionRun"]] = relationship(back_populates="dq_issues")


class APIKey(Base):
    """Hashed API keys for Serve API consumers."""

    __tablename__ = "api_key"
    __table_args__ = (
        UniqueConstraint("key_hash", name="uq_api_key_hash"),
        Index("idx_api_key_revoked", "revoked_at"),
        Index("idx_api_key_owner", "owner"),
        CheckConstraint("kind IN ('serve', 'admin')", name="api_key_kind_valid"),
        CheckConstraint(
            "role IS NULL OR role IN ('owner', 'operator', 'viewer')",
            name="api_key_role_valid",
        ),
        CheckConstraint(
            "intraday_download_daily_limit >= 0",
            name="api_key_intraday_download_daily_limit_nonnegative",
        ),
    )
    # Never read server defaults back with RETURNING: the candidate release's
    # deploy credential check inserts keys before its migrations have run, so an
    # insert must not name a column the previous schema lacks.
    __mapper_args__ = {"eager_defaults": False}

    key_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="serve", server_default="serve"
    )
    name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    owner: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    role: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    tier: Mapped[str] = mapped_column(String(30), nullable=False, default="standard")
    scopes: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    rate_limit_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    rate_limit_window: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    page_size_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=1000)
    # Object URLs the key may be given per UTC day by the intraday download
    # manifest; the key also needs the ``intraday_download`` scope.  Only the
    # database supplies the default: an insert that does not name the column
    # omits it, so the deploy credential check of a candidate release still
    # works against the schema before this column's migration.
    intraday_download_daily_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="5000"
    )
    usage_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rotated_from_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("api_key.key_id"), nullable=True
    )


class AdminUser(Base):
    """Named human administrator authenticated with a password and session."""

    __tablename__ = "admin_user"
    __table_args__ = (
        UniqueConstraint("username", name="uq_admin_user_username"),
        Index("idx_admin_user_role_active", "role", "is_active"),
        CheckConstraint("role IN ('owner', 'operator', 'viewer')", name="admin_user_role_valid"),
    )

    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    username: Mapped[str] = mapped_column(String(100), nullable=False)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    disabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    password_changed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AdminSession(Base):
    """Revocable, hashed opaque session for an Admin user."""

    __tablename__ = "admin_session"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_admin_session_token_hash"),
        Index("idx_admin_session_user_active", "user_id", "revoked_at"),
        Index("idx_admin_session_expires", "expires_at"),
    )

    session_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("admin_user.user_id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class CredentialUsageRollup(Base):
    """Near-real-time aggregate usage for DB-backed credentials."""

    __tablename__ = "credential_usage_rollup"
    __table_args__ = (
        UniqueConstraint("credential_kind", "credential_id", name="uq_credential_usage_ref"),
    )

    usage_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    credential_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    credential_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    request_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_endpoint: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    last_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class IntradayDownloadUsage(Base):
    """Object URLs one Serve key was given on one UTC day.

    The only table the Serve role writes: the intraday download manifest
    charges it atomically, within the key's daily limit, before issuing URLs.
    """

    __tablename__ = "intraday_download_usage"
    __table_args__ = (
        CheckConstraint(
            "object_count >= 0", name="intraday_download_usage_object_count_nonnegative"
        ),
    )

    key_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("api_key.key_id", ondelete="CASCADE"),
        primary_key=True,
    )
    usage_date: Mapped[date] = mapped_column(Date, primary_key=True)
    object_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AdminAuditEvent(Base):
    """Immutable attribution record for Admin identity and credential mutations."""

    __tablename__ = "admin_audit_event"
    __table_args__ = (
        Index("idx_admin_audit_event_created", "created_at"),
        Index("idx_admin_audit_event_resource", "resource_type", "resource_id"),
    )

    event_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid7)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    actor_display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(30), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(100), nullable=False)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DeliveryMemberEvidence(Base):
    """A member actually written to canonical by a terminal normalization run.

    Independent of the mutable latest canonical run_id; minute completeness
    still requires the original run's coherent sequence group.
    """

    __tablename__ = "delivery_member_evidence"
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("ingestion_run.run_id", ondelete="RESTRICT"), primary_key=True
    )
    member_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
