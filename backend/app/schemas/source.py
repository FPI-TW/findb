"""Pydantic schemas for the versioned Source API surface."""

from datetime import date, datetime, time
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.eod_completion import EODCompletionEvidence
from app.schemas.historical_backfill import HistoricalResultEvidence
from app.services.slot_identity import CanonicalSlotId
from app.utils import ensure_utc


class SchedulerDeploymentReadiness(BaseModel):
    provider: str
    scheduler_key: str
    ready: bool
    checked_at: datetime


class RunFailureCode(StrEnum):
    """Stable terminal normalization codes exposed by Source run status.

    Source run 狀態對外提供的穩定標準化終態代碼。
    """

    DATASET_CONTRACT_INVALID = "DATASET_CONTRACT_INVALID"
    DATASET_INACTIVE = "DATASET_INACTIVE"
    DATASET_NOT_FOUND = "DATASET_NOT_FOUND"
    EOD_PARTITION_UNAVAILABLE = "EOD_PARTITION_UNAVAILABLE"
    NORMALIZER_NOT_CONFIGURED = "NORMALIZER_NOT_CONFIGURED"
    RAW_PAYLOAD_MISSING = "RAW_PAYLOAD_MISSING"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"


class IngestResponse(BaseModel):
    """Stable response used by contract reruns.

    contract 重跑使用的穩定回應。
    """

    success: bool
    run_id: UUID
    status: str
    message: str


class SchedulerControlPollRequest(BaseModel):
    """Fetcher heartbeat and observed-state report.

    Fetcher 的 heartbeat 與觀察到的狀態回報。
    """

    observed_state: Literal["running", "stopped"]
    cycle_started_at: datetime | None = None
    cycle_completed_at: datetime | None = None
    last_error: str | None = Field(default=None, max_length=4000)
    # The consumer's execution lane. A default-lane consumer sends none and reports
    # on the control row; another lane's report is kept per lane.
    lane: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,29}$")

    @field_validator("cycle_started_at", "cycle_completed_at")
    @classmethod
    def normalize_timestamps(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None


class SchedulerControlPollResponse(BaseModel):
    success: Literal[True] = True
    scheduler_key: str
    provider: str
    dataset_keys: list[str]
    slot_id: CanonicalSlotId
    scheduled_local_time: time
    timezone: str
    desired_state: Literal["running", "stopped"]
    revision: int
    server_time: datetime


# Alias retained for callers that refer to this operation as a heartbeat.
SchedulerHeartbeatRequest = SchedulerControlPollRequest


class CanonicalIngestResponse(BaseModel):
    """Accepted response for the versioned canonical ingest endpoint.

    帶版本的 canonical ingest 端點接受請求時的回應。
    """

    success: Literal[True] = True
    attempt_id: UUID
    run_id: UUID
    status: str
    schema_id: str
    schema_version: int
    message: str


class IngressErrorDetail(BaseModel):
    """Stable machine-readable canonical ingest error.

    穩定、機器可讀的 canonical ingest 錯誤。
    """

    code: str
    message: str


class IngressErrorResponse(BaseModel):
    """Canonical ingest error; lineage is absent if attempt persistence failed.

    Canonical ingest 錯誤；若導入嘗試未能保存，則不含 lineage。
    """

    success: Literal[False] = False
    attempt_id: UUID | None = None
    error: IngressErrorDetail


class IngestionAttemptResponse(BaseModel):
    """Source-client-scoped canonical ingestion attempt status.

    限於 Source client 範圍的 canonical 導入嘗試狀態。
    """

    model_config = ConfigDict(from_attributes=True)

    attempt_id: UUID
    run_id: UUID | None = None
    dataset_key: str | None = None
    source: str | None = None
    schema_id: str | None = None
    schema_version: int | None = None
    request_key: str | None = None
    idempotency_key: str | None = None
    status: str
    http_status: int | None = None
    failure_code: str | None = None
    error_message: str | None = None
    failure_details: dict[str, Any] | None = None
    created_at: datetime
    completed_at: datetime | None = None


class RunStatusResponse(BaseModel):
    """Ingestion run status response.

    匯入執行狀態查詢回應。
    """

    run_id: UUID
    dataset_key: str
    schema_id: str | None = None
    schema_version: int | None = None
    status: str
    started_at: datetime | None = None
    completed_at: datetime | None = None
    total_records: int = 0
    success_records: int = 0
    failed_records: int = 0
    error_message: str | None = None
    failure_code: RunFailureCode | None = None
    attempt_count: int = 0
    max_attempts: int = 5
    next_retry_at: datetime | None = None
    precedence_rejected: bool = Field(
        default=False,
        description=(
            "Source precedence retained the existing row for this single-record run. "
            "The run made no canonical write.\n\n"
            "這筆單列匯入依來源優先規則保留了既有資料，未寫入標準行情。"
        ),
    )
    dq_error_types: list[str] = Field(
        default_factory=list,
        description=(
            "Distinct DQ issue types of the run's error-severity issues, sorted. A historical "
            "backfill reports a rejected row's reason from them (for example SPLIT_UNVERIFIED).\n\n"
            "此 run 中嚴重度為 error 的 DQ 類別（去重、排序）。歷史回補依此回報受阻列的原因"
            "（例如 SPLIT_UNVERIFIED）。"
        ),
    )


class DatasetInfo(BaseModel):
    """Dataset information.

    資料集資訊。
    """

    dataset_key: str
    name: str
    description: str | None = None
    asset_class: str
    market: str
    frequency: str
    is_active: bool
    schema_id: str | None = None
    accepted_schema_versions: list[int] = Field(default_factory=list)
    current_schema_version: int | None = None
    schema_enforcement: str | None = None


class DatasetListResponse(BaseModel):
    """Dataset list response.

    資料集列表回應。
    """

    success: bool = True
    data: list[DatasetInfo]


class HistoricalBackfillClaimResponse(BaseModel):
    """Provider-neutral work item. It deliberately contains no credentials.

    供應商中立的工作項目，刻意不含任何憑證。
    """

    success: Literal[True] = True
    item_id: UUID | None = None
    request_id: UUID | None = None
    request_key: str | None = None
    provider: str | None = None
    dataset_key: str | None = None
    market: str | None = None
    trade_date: date | None = None
    lease_token: UUID | None = None
    lease_expires_at: datetime | None = None
    universe_snapshot: dict | None = None


class HistoricalBackfillItemUpdateRequest(BaseModel):
    status: Literal["completed", "partial", "failed"]
    lease_token: UUID
    run_id: UUID | None = None
    failure_code: str | None = Field(default=None, max_length=50)
    failure_message: str | None = Field(default=None, max_length=1000)
    result_evidence: HistoricalResultEvidence | EODCompletionEvidence | None = None


class HistoricalAcquisitionRequest(BaseModel):
    lease_token: UUID


class AcquisitionAuthorizationResponse(BaseModel):
    acquisition_allowed: bool
    provider: str
    checked_at: datetime
    max_age_seconds: Literal[5] = 5
    lease_expires_at: datetime | None = None
    item_id: UUID | None = None
    request_id: UUID | None = None
    dataset_key: str | None = None
    scheduler_key: str | None = None
    dataset_keys: list[str] = Field(default_factory=list)
