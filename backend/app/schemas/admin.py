"""Admin API 使用的 Pydantic schema。"""

from base64 import b64decode
from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Any, Literal, Optional
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.execution_profiles import ExecutionProfile
from app.schemas.common import PaginatedResponse, PaginationInfo
from app.schemas.execution_config import FeedScheduleView
from app.schemas.full_market import (
    CalendarSkipResponse,
    DeliveryPlanResponse,
    DeliverySummaryResponse,
)
from app.services.slot_identity import CanonicalSlotId
from app.utils import ensure_utc, utc_now

# ── Provider historical backfill ────────────────────────────────────────────


class ProviderWorkCutoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocol: Literal["provider-work-v1"]
    environment: Literal["local", "staging", "production"]
    host_id: str = Field(min_length=1, max_length=100)
    inventory_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    checked_at: datetime
    host_lock_identities: dict[str, str]


HistoricalBackfillStatus = Literal[
    "queued", "running", "completed", "partial", "failed", "cancelled"
]
HistoricalBackfillItemStatus = Literal[
    "pending",
    "running",
    "completed",
    "partial",
    "failed",
    "cancelled",
    "skipped_calendar",
    "skipped_no_members",
]
# A symbol an intraday request may choose; the same shape its stored day keeps.
HistoricalBackfillSymbol = Annotated[
    str, StringConstraints(pattern=r"^\^?[A-Za-z0-9][A-Za-z0-9._-]{0,49}$")
]
SYMBOLS_DESCRIPTION = (
    "Feeds that take a symbol list only (intraday feeds and the daily feeds of "
    "Twelve Data, FinLab, FactSet, HKEX and FMP; TWSE and TPEx feeds have one "
    "member per date and take none): fetch just these symbols on each date that "
    "lists them. FactSet skips existing bars even for named symbols. Other feeds fetch them again. An index symbol may "
    "start with `^`. Implies `member_scope=symbols`.\n\n"
    "僅限接受代號清單的 feed（盤中 feed，以及 Twelve Data、FinLab、FactSet、HKEX、FMP 的日線；"
    "TWSE 與 TPEx 每個日期只有一個成員，不接受）：每個日期只抓名單中有的這些代號，"
    "FactSet 會跳過已存在的日線，其他來源會重新抓取。指數代號可以 `^` 開頭。指定時範圍即為 `symbols`。"
)
MEMBER_SCOPE_DESCRIPTION = (
    "Which members each date fetches, for feeds that select members (every feed but "
    "TAIFEX futures, whose members come from the date's report). `gaps` (the "
    "default) fetches members the date has no result for: no row written by this "
    "provider, no no-data proof, not known unavailable. `symbols` fetches the given "
    "`symbols`. `all` fetches every member to replace stored values, such as a "
    "provider's preliminary daily values. Only daily feeds except FactSet support it. TAIFEX always fetches "
    "every member and accepts only `all` or no value.\n\n"
    "可選成員的 feed（TAIFEX 期貨以外的 feed；期貨的成員來自當日報表）每個日期要抓哪些成員。"
    "`gaps`（預設）只抓該日還沒有結果的成員：沒有這個 provider 寫入的資料、沒有無資料證據、"
    "也不是已知取不到。`symbols` 只抓指定的 `symbols`。`all` 抓全部成員以取代已存的值，"
    "例如 provider 的每日初值。僅限 FactSet 以外的日線 feed。TAIFEX 一律抓全部成員，只接受 `all` 或不指定。"
)


GRANULARITY_DESCRIPTION = (
    "`date` (the default) backfills each trading date of the range. `month` backfills "
    "whole calendar months of an intraday feed: `start_date` must be a month's first "
    "day and `end_date` a finished month's last day; each month delivers every "
    "symbol's month at once and writes it straight into the month object. A month "
    "uses the feed's current list, fetches only days without a daily plan that are not "
    "stored yet, and is not limited by the lookback window.\n\n"
    "`date`（預設）逐一回補範圍內的交易日。`month` 以整個日曆月回補盤中 feed："
    "`start_date` 須為月初、`end_date` 須為已結束月份的月底；每個月份一次交付每檔的整月資料，"
    "直接寫入月檔。月份回補使用 feed 目前的名單，只抓沒有 daily plan 且尚未儲存的交易日，"
    "不受回補窗口限制。"
)


class HistoricalBackfillCreateRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=50, pattern=r"^[a-z0-9_]+$")
    dataset_key: str = Field(min_length=1, max_length=50)
    start_date: date
    end_date: date
    request_key: str = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    symbols: list[HistoricalBackfillSymbol] | None = Field(
        default=None, min_length=1, max_length=200, description=SYMBOLS_DESCRIPTION
    )
    member_scope: Literal["gaps", "symbols", "all"] | None = Field(
        default=None, description=MEMBER_SCOPE_DESCRIPTION
    )
    granularity: Literal["date", "month"] = Field(
        default="date", description=GRANULARITY_DESCRIPTION
    )

    @field_validator("end_date")
    @classmethod
    def validate_dates(cls, value: date, info: Any) -> date:
        start = info.data.get("start_date")
        if start is not None and value < start:
            raise ValueError("end_date must not precede start_date")
        return value


class HistoricalBackfillItemResponse(BaseModel):
    item_id: UUID
    trade_date: date
    status: HistoricalBackfillItemStatus
    calendar_snapshot: dict[str, Any] | None = None
    result_evidence: dict[str, Any] | None = None
    # Served symbols outside the frozen cohort that the date wrote.
    unlisted_symbols: list[str] | None = None
    # Members of the settled date that wrote no data, by reason (else outcome),
    # e.g. ``split_unverified`` or ``no_source_row``.
    member_reasons: dict[str, int] | None = None
    # Dated-release dates only: ``dated`` (the date's own release) or
    # ``earliest_release_backward`` (before the first release; survivorship bias).
    release_basis: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    run_id: UUID | None = None
    model_config = ConfigDict(from_attributes=True)


class HistoricalBackfillRequestResponse(BaseModel):
    request_id: UUID
    request_key: str
    provider: str
    dataset_key: str
    market: str
    start_date: date
    end_date: date
    status: HistoricalBackfillStatus
    created_by: str
    # ``month``: each item is one calendar month of an intraday feed (#731).
    granularity: Literal["date", "month"] = "date"
    cancelled_by: str | None = None
    cancelled_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    created_at: datetime
    updated_at: datetime
    items: list[HistoricalBackfillItemResponse] = Field(default_factory=list)
    # Items per status; a list read fills it whether or not it carries the items.
    item_counts: dict[str, int] = Field(default_factory=dict)
    model_config = ConfigDict(from_attributes=True)


class HistoricalBackfillRequestListResponse(PaginatedResponse[HistoricalBackfillRequestResponse]):
    pass


class HistoricalBackfillItemListResponse(PaginatedResponse[HistoricalBackfillItemResponse]):
    pass


class HistoricalBackfillScopeResponse(BaseModel):
    provider: str
    dataset_key: str
    market: str
    executable: bool


class HistoricalBackfillScopeListResponse(BaseModel):
    data: list[HistoricalBackfillScopeResponse]


class HistoricalBackfillPreviewRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=50, pattern=r"^[a-z0-9_]+$")
    dataset_key: str = Field(min_length=1, max_length=50)
    start_date: date
    end_date: date
    symbols: list[HistoricalBackfillSymbol] | None = Field(
        default=None, min_length=1, max_length=200, description=SYMBOLS_DESCRIPTION
    )
    member_scope: Literal["gaps", "symbols", "all"] | None = Field(
        default=None, description=MEMBER_SCOPE_DESCRIPTION
    )
    granularity: Literal["date", "month"] = Field(
        default="date", description=GRANULARITY_DESCRIPTION
    )


class HistoricalBackfillPreviewDay(BaseModel):
    trade_date: date
    valid: bool
    reason: str | None = None
    # Members a request created now would freeze for the date; None when the
    # date's own report decides them or no release applies yet. An intraday date
    # counts only the members it would fetch: its gaps or the chosen symbols.
    members: int | None = None


class HistoricalBackfillPreviewMonth(BaseModel):
    """One month of a month backfill preview (#731).

    一個月份回補預覽中的月份（#731）。
    """

    month: date = Field(description="The month's first day.\n\n該月第一天。")
    days: int = Field(
        description=(
            "Open trading days to fetch: those without a daily plan.\n\n"
            "要抓的開市日：沒有 daily plan 的交易日。"
        )
    )
    members: int | None = Field(
        default=None,
        description=(
            "Members of the current list, or the chosen symbols.\n\n目前名單的成員數，或指定代號數。"
        ),
    )


class HistoricalBackfillPreviewResponse(BaseModel):
    provider: str
    dataset_key: str
    market: str | None = None
    scope_valid: bool
    scope_reason: str | None = None
    days: list[HistoricalBackfillPreviewDay]
    # A month backfill's preview lists months instead of days.
    months: list[HistoricalBackfillPreviewMonth] = Field(default_factory=list)


# ── Managed trading calendars ───────────────────────────────────────────────


CalendarDayStatus = Literal["open", "closed", "settlement_only"]


class CalendarMarketRequest(BaseModel):
    market: str = Field(min_length=1, max_length=10)
    display_name: str = Field(min_length=1, max_length=100)
    timezone: str = Field(min_length=1, max_length=64)
    weekend_days: list[int] = Field(default_factory=lambda: [5, 6], max_length=7)
    default_session_open: Optional[time] = None
    default_session_close: Optional[time] = None
    active: bool = True

    @field_validator("weekend_days")
    @classmethod
    def validate_weekend_days(cls, value: list[int]) -> list[int]:
        if any(day < 0 or day > 6 for day in value):
            raise ValueError("weekend_days must contain ISO weekday indexes 0 through 6")
        return sorted(set(value))

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be a valid IANA timezone") from exc
        return value


class CalendarMarketResponse(CalendarMarketRequest):
    created_at: datetime | None = None
    updated_at: datetime | None = None
    model_config = ConfigDict(from_attributes=True)


class CalendarDayInput(BaseModel):
    trade_date: date
    status: CalendarDayStatus
    holiday_name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=2000)
    session_open: Optional[time] = None
    session_close: Optional[time] = None


class CalendarJsonPreviewRequest(BaseModel):
    market: str = Field(min_length=1, max_length=10)
    year: int = Field(ge=1900, le=2200)
    coverage_mode: Literal["exceptions", "full_year"] = "exceptions"
    days: list[CalendarDayInput] = Field(max_length=366)
    source_filename: Optional[str] = Field(default=None, max_length=255)


class CalendarCsvPreviewRequest(BaseModel):
    """Base64 transport avoids retaining multipart uploads and caps request size.

    以 Base64 傳送可避免保留 multipart 上傳檔案，並限制請求大小。
    """

    market: str = Field(min_length=1, max_length=10)
    year: int = Field(ge=1900, le=2200)
    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=1_400_000)

    @field_validator("content_base64")
    @classmethod
    def validate_base64(cls, value: str) -> str:
        try:
            if len(b64decode(value, validate=True)) > 1_000_000:
                raise ValueError("CSV exceeds 1 MiB")
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("content_base64 must be valid base64") from exc
        return value


class CalendarPreviewResponse(BaseModel):
    batch_id: UUID
    market: str
    year: int
    input_format: str
    detected_encoding: Optional[str] = None
    base_revision: int
    summary: dict[str, int]
    warnings: list[str]
    errors: list[str]
    days: list[CalendarDayInput]
    expires_at: datetime


class CalendarApplyRequest(BaseModel):
    expected_revision: int = Field(ge=0)


class CalendarMutationRequest(BaseModel):
    expected_revision: int = Field(ge=0)
    status: CalendarDayStatus
    holiday_name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=2000)
    session_open: Optional[time] = None
    session_close: Optional[time] = None
    reason: str = Field(min_length=1, max_length=500)


class CalendarPublishRequest(BaseModel):
    expected_revision: int = Field(ge=1)


class CalendarRollbackRequest(BaseModel):
    target_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)


class CalendarRevisionResponse(BaseModel):
    market: str
    year: int
    revision: int
    status: Literal["draft", "published", "superseded"]
    expected_days: int
    actual_days: int
    timezone: str
    source_kind: str
    source_filename: Optional[str] = None
    published_at: Optional[datetime] = None
    updated_at: datetime
    coverage_complete: bool


class CalendarManagedDayResponse(CalendarDayInput):
    market: str
    is_open: bool
    revision: int
    source_kind: str


class CalendarYearResponse(BaseModel):
    revision: CalendarRevisionResponse
    days: list[CalendarManagedDayResponse]
    published_revision: CalendarRevisionResponse | None = None


class CalendarImportResponse(BaseModel):
    id: UUID
    market: str
    year: int
    input_format: str
    source_filename: Optional[str] = None
    source_sha256: Optional[str] = None
    base_revision: int
    status: str
    revision: Optional[int] = None
    created_by: Optional[str] = None
    created_at: datetime
    expires_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ── EOD Correction ────────────────────────────────────────────────────────────


class PatchEODRequest(BaseModel):
    """MarketDataEOD correction request body.

    Only the OHLCV fields that are explicitly provided are updated, and correction_reason is required.

    MarketDataEOD 修正請求內容。

    只會更新明確提供的 OHLCV 欄位，且必須提供 correction_reason。
    """

    correction_reason: str = Field(..., min_length=1, max_length=2000)
    open: Optional[Decimal] = Field(default=None, ge=0)
    high: Optional[Decimal] = Field(default=None, ge=0)
    low: Optional[Decimal] = Field(default=None, ge=0)
    close: Optional[Decimal] = Field(default=None, ge=0)
    volume: Optional[int] = Field(default=None, ge=0)
    total_ticks: Optional[int] = Field(default=None, ge=0)
    turnover: Optional[Decimal] = Field(default=None, ge=0)


class PatchEODResponse(BaseModel):
    """Response after a daily bar correction.

    日 K 資料修正後的回應。
    """

    success: bool = True
    correction_id: UUID
    record_id: UUID
    instrument_id: UUID
    trade_date: date
    message: str

    model_config = ConfigDict(from_attributes=True)


# ── DQ Issue Resolution ────────────────────────────────────────────────────────


class DQIssueResponse(BaseModel):
    """A single data quality issue record.

    單一資料品質問題紀錄。
    """

    id: UUID
    run_id: Optional[UUID] = None
    instrument_id: Optional[UUID] = None
    trade_date: Optional[date] = None
    issue_type: str
    severity: str
    description: Optional[str] = None
    source: Optional[str] = None
    provider: Optional[str] = None
    dataset_key: Optional[str] = None
    schema_id: Optional[str] = None
    schema_version: Optional[int] = None
    raw_payload_id: Optional[UUID] = None
    raw_available: bool = False
    fetched_at: Optional[datetime] = None
    request_key: Optional[str] = None
    batch_data_date: Optional[date] = None
    policy_detail: Optional[dict[str, Any]] = None
    resolved: bool
    resolved_at: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class DQIssueListResponse(PaginatedResponse[DQIssueResponse]):
    """A paginated list of data quality issues.

    分頁的資料品質問題列表。
    """

    pass


class ResolveDQIssueRequest(BaseModel):
    """Request body that marks a data quality issue resolved.

    將資料品質問題標記為已解決的請求內容。
    """

    correction_reason: str = Field(..., min_length=1, max_length=2000)


class ResolveDQIssueResponse(BaseModel):
    """Response after a data quality issue is resolved.

    資料品質問題解決後的回應。
    """

    success: bool = True
    correction_id: UUID
    issue_id: UUID
    resolved_at: datetime
    message: str

    model_config = ConfigDict(from_attributes=True)


# ── Correction List ────────────────────────────────────────────────────────────


class CorrectionResponse(BaseModel):
    """A single correction audit record.

    單一修正稽核紀錄。
    """

    id: UUID
    table_name: str
    record_id: UUID
    instrument_id: Optional[UUID] = None
    trade_date: Optional[date] = None
    corrected_by: str
    correction_reason: str
    before_snapshot: Optional[dict[str, Any]] = None
    after_snapshot: Optional[dict[str, Any]] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CorrectionListResponse(PaginatedResponse[CorrectionResponse]):
    """A paginated list of correction audit records.

    分頁的修正稽核紀錄列表。
    """

    pass


# ── Raw Payload ────────────────────────────────────────────────────────────────


class RawPayloadResponse(BaseModel):
    """A single raw market payload record.

    單一原始市場資料紀錄。
    """

    raw_payload_id: UUID
    idempotency_key: str
    run_id: UUID
    dataset_key: str
    source: str
    schema_id: Optional[str] = None
    schema_version: Optional[int] = None
    request_key: str
    payload: Optional[Any] = None
    fetched_at: datetime
    expire_at: datetime
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RawPayloadListResponse(PaginatedResponse[RawPayloadResponse]):
    """A paginated list of raw payloads.

    分頁的原始資料列表。
    """

    pass


class BulkRerunResponse(BaseModel):
    """Result of a bulk rerun.

    批次重新執行的回應。
    """

    queued: int
    skipped: int
    errors: int
    new_run_ids: list[str]
    error_details: list[str]


class SourceClientCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    source_name: str = Field(..., min_length=1, max_length=50)
    allowed_datasets: Optional[list[str]] = None
    rate_limit_requests: int = Field(default=100, ge=1)
    rate_limit_window: int = Field(default=60, ge=1)
    owner: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = None
    expires_at: Optional[datetime] = None

    @field_validator("expires_at")
    @classmethod
    def validate_expiry(cls, value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        value = ensure_utc(value)
        if value <= utc_now():
            raise ValueError("expires_at must be in the future")
        return value


class SourceClientResponse(BaseModel):
    client_id: UUID
    name: str
    source_name: str
    owner: Optional[str] = None
    description: Optional[str] = None
    fingerprint: Optional[str] = None
    allowed_datasets: Optional[list[str]] = None
    rate_limit_requests: int
    rate_limit_window: int
    created_at: datetime
    updated_at: datetime
    revoked_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    rotated_from_id: Optional[UUID] = None
    usage_count: int = 0
    last_used_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class SourceClientCreateResponse(BaseModel):
    success: bool = True
    api_key: str
    data: SourceClientResponse


class SourceClientListResponse(BaseModel):
    success: bool = True
    data: list[SourceClientResponse]


class QueueHealthResponse(BaseModel):
    counts: dict[str, int]
    oldest_queued_at: Optional[datetime] = None
    oldest_queued_age_seconds: Optional[float] = None
    unpublished_outbox: int
    oldest_unpublished_outbox_at: Optional[datetime] = None
    oldest_unpublished_outbox_age_seconds: Optional[float] = None
    expired_leases: int
    retry_exhausted: int
    last_worker_heartbeat_at: Optional[datetime] = None
    worker_heartbeat_age_seconds: Optional[float] = None
    missing_deliveries: int
    oldest_missing_delivery_at: Optional[datetime] = None
    oldest_missing_delivery_age_seconds: Optional[float] = None


class MissingDeliveryAlertResponse(BaseModel):
    execution_profile: ExecutionProfile = "full_market"
    alert_id: UUID
    dataset_key: str
    source: str
    schema_id: str
    schema_version: int
    expected_data_date: date
    status: str
    first_detected_at: datetime
    last_detected_at: datetime
    resolved_at: Optional[datetime] = None
    details: Optional[dict[str, Any]] = None

    model_config = ConfigDict(from_attributes=True)


class MissingDeliveryAlertListResponse(PaginatedResponse[MissingDeliveryAlertResponse]):
    pass


class UniverseReleaseAdminResponse(BaseModel):
    release_id: UUID
    dataset_key: str
    provider: str
    effective_date: date
    observed_at: datetime
    status: Literal["candidate", "published"]
    member_count: int
    member_sha256: str
    semantic_member_sha256: str
    change_count: int
    change_ratio: float
    created_at: datetime
    published_at: datetime | None = None
    published_by: str | None = None
    approval_note: str | None = None
    comparison_release_id: UUID | None = None


class UniverseReleaseListResponse(PaginatedResponse[UniverseReleaseAdminResponse]):
    pass


class UniverseRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: str = Field(min_length=1, max_length=50)
    dataset_key: str = Field(min_length=1, max_length=50)
    # Recorded as the approval note of the release this refresh publishes.
    evidence_note: str = Field(min_length=5, max_length=500)


class UniverseRefreshResponse(BaseModel):
    work_id: UUID
    provider: str
    dataset_key: str
    state: str
    requested_by: str
    requested_at: datetime
    note: str
    completed_at: datetime | None = None
    failure_code: str | None = None


class UniverseFeedResponse(BaseModel):
    provider: str
    dataset_key: str
    published: UniverseReleaseAdminResponse | None = None
    candidate: UniverseReleaseAdminResponse | None = None
    refresh: UniverseRefreshResponse | None = None


class UniverseFeedListResponse(BaseModel):
    data: list[UniverseFeedResponse]


class UniverseMemberChangeResponse(BaseModel):
    member_key: str
    changed_fields: list[str]
    before: dict[str, Any]
    after: dict[str, Any]


class UniverseReleaseDiffResponse(BaseModel):
    release: UniverseReleaseAdminResponse
    comparison_release: UniverseReleaseAdminResponse | None = None
    added: list[dict[str, Any]]
    removed: list[dict[str, Any]]
    changed: list[UniverseMemberChangeResponse]
    unchanged_count: int


HKT3Phase = Literal[
    "scheduled", "reports_pending", "awaiting_dispatch", "queued", "running", "settled"
]


class HKT3Status(BaseModel):
    """Hong Kong retry counts and deadline for one trade date.

    單一交易日的港股補缺數量與期限。
    """

    active: bool
    pending_t3_count: int = Field(ge=0)
    actionable_gap_count: int = Field(ge=0)
    retry_at: AwareDatetime
    expires_at: AwareDatetime
    evaluated_at: AwareDatetime
    phase: HKT3Phase
    request_status: str | None = None
    dispatch_wait_scans: int = Field(default=0, ge=0)

    @property
    def defer(self) -> bool:
        return self.active and self.pending_t3_count > 0 and self.actionable_gap_count == 0


class MarketFreshnessFeedResponse(BaseModel):
    hk_t3: HKT3Status | None = None
    complement_at: datetime | None = None
    schedule: FeedScheduleView | None = None
    dataset_key: str
    source: str
    schema_id: Optional[str] = None
    schema_version: Optional[int] = None
    expected_data_date: Optional[date] = None
    latest_successful_data_date: Optional[date] = None
    last_fetched_at: Optional[datetime] = None
    last_completed_at: Optional[datetime] = None
    last_run_id: Optional[UUID] = None
    total_records: Optional[int] = None
    success_records: Optional[int] = None
    failed_records: Optional[int] = None
    policy_outcome: Optional[str] = None
    open_missing_delivery_alert: bool
    last_failure_code: Optional[str] = None
    configuration_error: Optional[str] = None
    runtime_eligible: bool = True
    activation_blockers: list[str] = Field(default_factory=list)
    status: Literal[
        "not_due", "fresh", "partial", "pending_complement", "late", "failed", "never_received"
    ]
    # Not fresh past the completion deadline; ``partial`` alone may still be delivering.
    overdue: bool = False


class PendingMarketFeedResponse(BaseModel):
    dataset_key: str
    blockers: list[str]


class MarketFreshnessResponse(BaseModel):
    execution_profile: ExecutionProfile = "full_market"
    # The first feed's market; ``markets`` lists every market the control covers.
    market: str
    markets: list[str] = Field(default_factory=list)
    scheduler_key: str
    provider: str
    dataset_keys: list[str] = Field(default_factory=list)
    # The control's own slot; ``slot_ids`` lists every slot of its feeds.
    slot_id: CanonicalSlotId
    slot_ids: list[CanonicalSlotId] = Field(default_factory=list)
    scheduled_local_time: time
    timezone: str
    desired_state: Literal["running", "stopped"]
    observed_state: Literal["running", "stopped"]
    revision: int
    last_heartbeat_at: Optional[datetime] = None
    last_cycle_started_at: Optional[datetime] = None
    last_cycle_completed_at: Optional[datetime] = None
    last_error: Optional[str] = None
    heartbeat_age_seconds: Optional[float] = None
    configuration_status: Literal["ready", "error"] = "ready"
    configuration_errors: list[str] = Field(default_factory=list)
    monitor_kind: Literal["bounded", "full_market"] = "bounded"
    activation_state: Optional[Literal["not_activated", "activated", "deactivated"]] = None
    active_dataset_keys: list[str] = Field(default_factory=list)
    pending_feeds: list[PendingMarketFeedResponse] = Field(default_factory=list)
    status: Literal[
        "not_due", "fresh", "partial", "pending_complement", "late", "failed", "never_received"
    ]
    expected_data_date: Optional[date] = None
    coverage_data_date: Optional[date] = None
    last_fetched_at: Optional[datetime] = None
    last_successful_update_at: Optional[datetime] = None
    last_complete_at: Optional[datetime] = None
    next_scheduled_at: datetime
    feed_count: int
    fresh_feed_count: int
    late_feed_count: int
    # Any runtime feed overdue; the freshness alarm reads this instead of ``status``.
    overdue: bool = False
    feeds: list[MarketFreshnessFeedResponse] = Field(default_factory=list)


class MarketFreshnessListResponse(BaseModel):
    success: bool = True
    data: list[MarketFreshnessResponse]


# ── Instrument Cache ──────────────────────────────────────────────────────────


class InstrumentCacheEODCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_date: Optional[date] = None
    latest_date: Optional[date] = None
    latest_close: Optional[Decimal] = None


class InstrumentCacheMinuteCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_bar_at: Optional[datetime] = None
    latest_bar_at: Optional[datetime] = None
    latest_close: Optional[Decimal] = None


class InstrumentCacheDateCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_date: date
    latest_date: date


class InstrumentCacheCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eod: Optional[InstrumentCacheEODCoverage] = None
    minute: Optional[InstrumentCacheMinuteCoverage] = None
    futures: Optional[InstrumentCacheEODCoverage] = None
    intraday_bars: Optional[InstrumentCacheDateCoverage] = None
    intraday_ticks: Optional[InstrumentCacheDateCoverage] = None
    exchange_quotes: Optional[InstrumentCacheDateCoverage] = None
    institutional_flows: Optional[InstrumentCacheDateCoverage] = None


class InstrumentCacheItem(BaseModel):
    """One item of the generated static instrument cache.

    產生後的靜態標的快取中的單一項目。
    """

    instrument_id: str = Field(..., min_length=1)
    market: Optional[str] = None
    asset_class: Optional[str] = None
    symbol: str = Field(..., min_length=1)
    name: Optional[str] = None
    currency: Optional[str] = None
    status: Optional[str] = None
    coverage: InstrumentCacheCoverage


class InstrumentCacheDocument(BaseModel):
    """The complete generated instruments.json document.

    完整產生後的 instruments.json 文件。
    """

    generated_at: str
    total: int = Field(..., ge=0)
    markets: list[str]
    asset_classes: list[str]
    data: list[InstrumentCacheItem]


class InstrumentCacheReplaceRequest(InstrumentCacheDocument):
    """Request body that replaces the instruments.json document.

    替換 instruments.json 文件的請求內容。
    """

    pass


class InstrumentCacheItemPatchRequest(BaseModel):
    """Request body that edits one cached instrument.

    編輯單一快取標的的請求內容。
    """

    market: Optional[str] = None
    asset_class: Optional[str] = None
    symbol: Optional[str] = Field(default=None, min_length=1)
    name: Optional[str] = None
    currency: Optional[str] = None
    status: Optional[str] = None
    coverage: Optional[InstrumentCacheCoverage] = None

    model_config = ConfigDict(extra="forbid")


class InstrumentCacheWriteResponse(BaseModel):
    """Response after instruments.json is written.

    寫入 instruments.json 後的回應。
    """

    success: bool = True
    message: str
    data: InstrumentCacheDocument


class InstrumentCacheItemUpdateResponse(BaseModel):
    """Response after one cached instrument is updated.

    更新單一快取標的後的回應。
    """

    success: bool = True
    message: str
    data: InstrumentCacheItem


# ── refresh_instrument_cache ──────────────────────────────────────────────────────────


class CacheTriggerResponse(BaseModel):
    message: str
    status: str


# ── API Keys ──────────────────────────────────────────────────────────────────


MAX_SERVE_PAGE_SIZE = 5000
MAX_INTRADAY_DOWNLOAD_DAILY_LIMIT = 1_000_000_000


class APIKeyCreateRequest(BaseModel):
    owner: str = Field(..., min_length=1, max_length=100)
    tier: str = Field(default="standard", min_length=1, max_length=30)
    scopes: list[str] = Field(default_factory=lambda: ["serve"])
    rate_limit_requests: int = Field(default=100, ge=1)
    rate_limit_window: int = Field(default=60, ge=1)
    # Up to the largest page any Serve route accepts (intraday ticks: 5000).
    page_size_limit: int = Field(default=1000, ge=1, le=MAX_SERVE_PAGE_SIZE)
    # Intraday download object URLs per UTC day; needs the intraday_download scope.
    intraday_download_daily_limit: int = Field(
        default=5000, ge=0, le=MAX_INTRADAY_DOWNLOAD_DAILY_LIMIT
    )
    name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = None
    expires_at: Optional[datetime] = None

    @field_validator("expires_at")
    @classmethod
    def validate_expiry(cls, value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        value = ensure_utc(value)
        if value <= utc_now():
            raise ValueError("expires_at must be in the future")
        return value


class APIKeyLimitsUpdateRequest(BaseModel):
    """New limits for a Serve API key; omitted fields keep their value.

    Serve API key 的新限制；省略的欄位維持原值。
    """

    rate_limit_requests: Optional[int] = Field(
        default=None,
        ge=1,
        description="Requests allowed per window.\n\n每個時間窗允許的請求數。",
    )
    rate_limit_window: Optional[int] = Field(
        default=None,
        ge=1,
        description="Rate-limit window in seconds.\n\n限流時間窗（秒）。",
    )
    page_size_limit: Optional[int] = Field(
        default=None,
        ge=1,
        le=MAX_SERVE_PAGE_SIZE,
        description="Largest `page_size` the key may request.\n\n此 key 可要求的最大 `page_size`。",
    )
    intraday_download_daily_limit: Optional[int] = Field(
        default=None,
        ge=0,
        le=MAX_INTRADAY_DOWNLOAD_DAILY_LIMIT,
        description=(
            "Intraday download object URLs per UTC day.\n\n每個 UTC 日可取得的盤中下載物件網址數。"
        ),
    )

    @model_validator(mode="after")
    def require_a_change(self) -> "APIKeyLimitsUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("at least one limit must be given")
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class APIKeyResponse(BaseModel):
    key_id: UUID
    kind: str = "serve"
    name: Optional[str] = None
    owner: str
    description: Optional[str] = None
    fingerprint: Optional[str] = None
    role: Optional[str] = None
    tier: str
    scopes: list[str]
    rate_limit_requests: int
    rate_limit_window: int
    page_size_limit: int
    intraday_download_daily_limit: int
    usage_count: int
    created_at: datetime
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    rotated_from_id: Optional[UUID] = None

    model_config = ConfigDict(from_attributes=True)


class APIKeyCreateResponse(BaseModel):
    success: bool = True
    api_key: str
    data: APIKeyResponse


class APIKeyListResponse(BaseModel):
    success: bool = True
    data: list[APIKeyResponse]


# ── Admin identity and unified credentials ───────────────────────────────────


class AdminUserResponse(BaseModel):
    user_id: UUID
    username: str
    display_name: str
    role: Literal["owner", "operator", "viewer"]
    is_active: bool
    must_change_password: bool
    created_at: datetime
    updated_at: datetime
    disabled_at: Optional[datetime] = None
    last_login_at: Optional[datetime] = None
    password_changed_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class BootstrapRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=100)
    display_name: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=12, max_length=256)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=1, max_length=256)


class SessionResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    user: AdminUserResponse


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=12, max_length=256)


class SuccessResponse(BaseModel):
    success: bool = True


class SchedulerControlLaneResponse(BaseModel):
    """The latest poll report of one non-default lane's consumer.

    單一非預設執行線 consumer 的最新輪詢回報。
    """

    lane: str
    observed_state: Literal["running", "stopped"]
    last_heartbeat_at: datetime
    last_cycle_started_at: Optional[datetime] = None
    last_cycle_completed_at: Optional[datetime] = None
    last_error: Optional[str] = None
    heartbeat_age_seconds: Optional[float] = None


class SchedulerControlResponse(BaseModel):
    feed_schedules: list[FeedScheduleView] = Field(default_factory=list)
    execution_profile: ExecutionProfile = "full_market"
    """A persisted scheduler control row plus its current heartbeat age."""

    scheduler_key: str
    provider: str
    dataset_keys: list[str]
    slot_id: CanonicalSlotId
    scheduled_local_time: time
    timezone: str
    desired_state: Literal["running", "stopped"]
    observed_state: Literal["running", "stopped"]
    revision: int
    last_heartbeat_at: Optional[datetime] = None
    last_cycle_started_at: Optional[datetime] = None
    last_cycle_completed_at: Optional[datetime] = None
    last_error: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    heartbeat_age_seconds: Optional[float] = None
    # The default lane's consumer reports in the fields above; each other lane here.
    lanes: list[SchedulerControlLaneResponse] = Field(default_factory=list)
    start_allowed: bool
    start_blockers: list[str]
    environment: str | None = None
    admission_id: str | None = None
    admitted_dataset_keys: list[str] = Field(default_factory=list)
    first_start_dates: dict[str, str | None] = Field(default_factory=dict)
    acquisition_allowed: bool | None = None
    acquisition_blockers: list[str] = Field(default_factory=list)
    declaration_sha256: str | None = None
    feed_readiness: list[dict] = Field(default_factory=list)
    capacity: dict = Field(default_factory=dict)
    # Admin-only runtime interpretation hints; the Source poll shape is unchanged.
    expected_cycle_interval_seconds: int | None = None
    running_since: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class SchedulerControlListResponse(BaseModel):
    success: bool = True
    data: list[SchedulerControlResponse]


class SchedulerControlMutationResponse(BaseModel):
    success: bool = True
    data: SchedulerControlResponse


class SchedulerControlUpdateRequest(BaseModel):
    desired_state: Literal["running", "stopped"]
    expected_revision: int = Field(ge=0)


# Short aliases make the control-plane schemas convenient for callers while
# preserving the explicit names used by the API handlers.
SchedulerUpdateRequest = SchedulerControlUpdateRequest


class AdminUserCreateRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=100)
    display_name: str = Field(..., min_length=1, max_length=100)
    role: Literal["owner", "operator", "viewer"]
    password: Optional[str] = Field(default=None, min_length=12, max_length=256)
    must_change_password: bool = True


class AdminUserUpdateRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    role: Optional[Literal["owner", "operator", "viewer"]] = None
    is_active: Optional[bool] = None


class PasswordResetRequest(BaseModel):
    password: Optional[str] = Field(default=None, min_length=12, max_length=256)


class AdminUserEnvelope(BaseModel):
    data: AdminUserResponse
    temporary_password: Optional[str] = None


class AdminUserListResponse(BaseModel):
    data: list[AdminUserResponse]


class CredentialCreateRequest(BaseModel):
    kind: Literal["source", "serve", "admin"]
    name: Optional[str] = Field(default=None, max_length=100)
    owner: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = None
    expires_at: Optional[datetime] = None
    source_name: Optional[str] = Field(default=None, max_length=50)
    allowed_datasets: Optional[list[str]] = None
    role: Optional[Literal["owner", "operator", "viewer"]] = None
    tier: str = "standard"
    scopes: Optional[list[str]] = None
    rate_limit_requests: int = Field(default=100, ge=1)
    rate_limit_window: int = Field(default=60, ge=1)
    # Up to the largest page any Serve route accepts (intraday ticks: 5000).
    page_size_limit: int = Field(default=1000, ge=1, le=MAX_SERVE_PAGE_SIZE)
    # Intraday download object URLs per UTC day; needs the intraday_download scope.
    intraday_download_daily_limit: int = Field(
        default=5000, ge=0, le=MAX_INTRADAY_DOWNLOAD_DAILY_LIMIT
    )

    @field_validator("expires_at")
    @classmethod
    def validate_expiry(cls, value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        value = ensure_utc(value)
        if value <= utc_now():
            raise ValueError("expires_at must be in the future")
        return value


class CredentialResponse(BaseModel):
    credential_ref: str
    id: Optional[UUID] = None
    kind: str
    name: str
    owner: Optional[str] = None
    description: Optional[str] = None
    status: Literal["active", "expiring", "expired", "revoked"]
    fingerprint: Optional[str] = None
    role: Optional[str] = None
    scopes: Optional[list[str]] = None
    policies: dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    usage_count: int = 0
    rotated_from_id: Optional[UUID] = None


class CredentialCreateResponse(BaseModel):
    api_key: str
    data: CredentialResponse


class CredentialListResponse(BaseModel):
    data: list[CredentialResponse]


class CredentialOverviewResponse(BaseModel):
    auth_mode: Literal["db_only"]
    serve_require_auth: bool
    counts: dict[str, int]
    auth_failure_counts: dict[str, int] = Field(default_factory=dict)
    usage_updated_at: Optional[datetime] = None


class DeliveryPlanDatasetsResponse(BaseModel):
    data: list[str]


class AdminDeliveryPlanResponse(DeliveryPlanResponse):
    """A plan as Admin lists it; `counts_synced` is false while stored counts catch up.

    List reads never reclassify a plan; the delivery monitor repairs counts that
    drifted, and the per-plan summary read still classifies on demand.

    Admin 列出的交付計畫；已儲存的計數尚未追上時，`counts_synced` 為 false。

    列表讀取從不重新分類交付計畫；delivery monitor 會修復偏移的計數，單一交付計畫的摘要讀取仍會在需要時分類。
    """

    counts_synced: bool = True
    hk_t3: HKT3Status | None = None
    complement_at: datetime | None = None


class AdminDeliverySummaryResponse(DeliverySummaryResponse):
    """A plan summary with gaps filtered and paged; `gaps_total` counts the filtered gaps.

    缺口經篩選並分頁的交付計畫摘要；`gaps_total` 是篩選後的缺口數。
    """

    gaps_total: int = 0
    hk_t3: HKT3Status | None = None
    complement_at: datetime | None = None


class DeliveryPlanListResponse(BaseModel):
    skipped: list[CalendarSkipResponse] = Field(default_factory=list)
    skipped_total: int = 0
    execution_policies: dict[str, dict[str, Any]] = Field(default_factory=dict)
    data: list[AdminDeliveryPlanResponse]


class PaginatedDeliveryPlanListResponse(DeliveryPlanListResponse):
    pagination: PaginationInfo


CompletenessState = Literal[
    "complete",
    "incomplete",
    "pending_complement",
    "late",
    "not_due",
    "not_planned",
    "closed",
    "not_started",
    "backfilled",
    "backfill_partial",
]


class CompletenessCounts(BaseModel):
    expected: int
    data: int
    no_data: int
    missing: int
    blocked: int
    unavailable: int
    mapping_gap: int
    unlisted_data: int


class CompletenessCell(BaseModel):
    """One feed on one exchange-local trade date.

    單一 feed 在單一交易所當地交易日的狀態。
    """

    trade_date: date
    state: CompletenessState
    hk_t3: HKT3Status | None = None
    complement_at: datetime | None = None
    plan_id: Optional[UUID] = None
    deadline_at: Optional[datetime] = None
    counts: Optional[CompletenessCounts] = None
    counts_synced: bool = True
    open_alert: bool = False
    # A date without a daily plan that a historical backfill settled.
    backfill_completed_at: Optional[datetime] = None


class CompletenessRow(BaseModel):
    dataset_key: str
    provider: str
    market: str
    first_start_date: Optional[date] = None
    latest_due_date: date
    cells: list[CompletenessCell]


class CompletenessResponse(BaseModel):
    execution_profile: ExecutionProfile = "full_market"
    date_from: date
    date_to: date
    evaluated_at: datetime
    rows: list[CompletenessRow]


# ── Symbol changes (#919) ───────────────────────────────────────────────────


class SymbolChangeCreateRequest(BaseModel):
    """A ticker change the Owner has confirmed.

    Owner 已確認的改代號。
    """

    model_config = ConfigDict(extra="forbid")

    market: str = Field(min_length=2, max_length=10, examples=["US"])
    asset_class: str = Field(default="equity", min_length=2, max_length=20)
    old_symbol: str = Field(min_length=1, max_length=50, examples=["UUU"])
    new_symbol: str = Field(min_length=1, max_length=50, examples=["DCM"])
    effective_date: date = Field(
        description=("First trade date under the new symbol.\n\n新代號的第一個交易日。"),
    )
    evidence: str = Field(
        min_length=1,
        max_length=2000,
        description=(
            "What the change rests on, such as a filing or exchange notice URL."
            "\n\n改代號的依據，例如公司申報文件或交易所公告的網址。"
        ),
    )


class SymbolChangeRetireRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(
        min_length=1,
        max_length=2000,
        description="Why the record no longer holds.\n\n這筆紀錄不再成立的原因。",
    )


class SymbolChangeResponse(BaseModel):
    change_id: UUID
    market: str
    asset_class: str
    old_symbol: str
    old_instrument_id: UUID
    new_symbol: str
    new_instrument_id: UUID
    effective_date: date
    evidence: str
    created_by: str
    created_at: datetime
    retired_by: Optional[str] = None
    retired_at: Optional[datetime] = None
    retired_reason: Optional[str] = None


class SymbolChangeListResponse(BaseModel):
    data: list[SymbolChangeResponse]


SymbolChangeCandidateStatus = Literal["open", "confirmed", "dismissed"]


class SymbolChangeCandidateResponse(BaseModel):
    """A listing that looks like it only changed its symbol.

    看起來只改了代號的同一檔標的。
    """

    candidate_id: UUID
    market: str
    asset_class: str
    exchange: str
    old_symbol: str
    new_symbol: str
    old_name: str = Field(description="Security name under the old symbol.\n\n舊代號的證券名稱。")
    new_name: str = Field(description="Security name under the new symbol.\n\n新代號的證券名稱。")
    effective_date: date = Field(
        description=(
            "Effective date of the first release listing the new symbol."
            "\n\n第一個列出新代號的名單的生效日。"
        )
    )
    provider: str
    dataset_key: str
    detected_at: datetime
    status: SymbolChangeCandidateStatus
    decided_by: Optional[str] = None
    decided_at: Optional[datetime] = None
    decision_note: Optional[str] = None
    change_id: Optional[UUID] = None
    old_instrument_id: Optional[UUID] = Field(
        default=None,
        description=(
            "The old symbol's instrument; a confirmation needs both."
            "\n\n舊代號的 instrument；確認時兩邊都要有。"
        ),
    )
    new_instrument_id: Optional[UUID] = Field(
        default=None,
        description=(
            "The new symbol's instrument, created with its first stored row."
            "\n\n新代號的 instrument，寫入第一筆資料時建立。"
        ),
    )
    recorded_change_id: Optional[UUID] = Field(
        default=None,
        description=(
            "A live record that already links the two symbols.\n\n已連結這兩個代號的有效紀錄。"
        ),
    )
    suggested_evidence: str = Field(
        description=(
            "What the candidate rests on, to complete with a notice or filing."
            "\n\n候選的依據摘要，可再補上公告或申報文件。"
        )
    )


class SymbolChangeCandidateListResponse(BaseModel):
    data: list[SymbolChangeCandidateResponse]


class SymbolChangeCandidateConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence: str = Field(
        min_length=1,
        max_length=2000,
        description=(
            "What the change rests on, such as an exchange notice URL."
            "\n\n改代號的依據，例如交易所公告的網址。"
        ),
    )


class SymbolChangeCandidateDismissRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(
        min_length=1,
        max_length=2000,
        description="Why the pair is not one listing.\n\n這兩個代號不是同一檔標的的原因。",
    )


class SymbolChangeCandidateConfirmResponse(BaseModel):
    candidate: SymbolChangeCandidateResponse
    change: SymbolChangeResponse
