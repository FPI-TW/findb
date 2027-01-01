"""Versioned Source API write paths.

The staging Source surface intentionally contains only the contract endpoint,
scheduler polling, run/attempt inspection, reruns, and dataset discovery.  All
market-specific legacy/direct routes were removed; providers must submit one
of the published versioned ingress contracts.
"""

import logging
from datetime import date
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import status as http_status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import verify_source_api_key
from app.api.v1.provider_work import router as provider_work_router
from app.dependencies import get_db
from app.execution_profiles import ExecutionProfile, unified_scheduler
from app.models.registry import DailyDeliveryPlan, DQIssue
from app.schemas.execution_config import ExecutionConfigQuery, ExecutionConfigResponse
from app.schemas.full_market import (
    CalendarSkipResponse,
    DeliveryOutcomeRequest,
    DeliveryPlanCreateRequest,
    DeliveryPlanResponse,
    DeliverySummaryResponse,
    SymbolChangeListRequest,
    SymbolChangeListResponse,
    UniverseListResponse,
    UniverseReleaseDetailResponse,
    UniverseReleaseResponse,
    UniverseSubmitRequest,
)
from app.schemas.full_market_readiness import EnrollmentVerification, ReadinessReport
from app.schemas.source import (
    AcquisitionAuthorizationResponse,
    CanonicalIngestResponse,
    DatasetInfo,
    DatasetListResponse,
    HistoricalAcquisitionRequest,
    HistoricalBackfillClaimResponse,
    HistoricalBackfillItemUpdateRequest,
    IngestionAttemptResponse,
    IngestResponse,
    IngressErrorDetail,
    IngressErrorResponse,
    RunFailureCode,
    RunStatusResponse,
    SchedulerControlPollRequest,
    SchedulerControlPollResponse,
    SchedulerDeploymentReadiness,
)
from app.services.canonical_ingestion import (
    CanonicalIngestRejectionError,
    accept_canonical_ingest,
)
from app.services.feed_schedule import execution_config
from app.services.full_market import (
    CALENDAR_UNPUBLISHED,
    DATED_UNIVERSE_REQUIRED,
    FullMarketError,
    create_plan,
    get_plan,
    get_universe,
    list_universes,
    record_outcome,
    submit_universe,
)
from app.services.full_market_admission import (
    AdmissionError,
    account_authorization,
    admission_projection,
    report_readiness,
    verify_enrollment,
)
from app.services.historical_backfill import (
    HistoricalBackfillConflictError,
    HistoricalBackfillError,
    HistoricalBackfillValidationError,
    authorize_item,
    claim_next_item,
    complete_item,
    eod_cohort,
    frozen_cohort,
    month_request,
    stored_month_days,
)
from app.services.ingestion import (
    DatasetAccessDeniedError,
    DatasetInactiveError,
    DatasetNotFoundError,
    IngestionService,
    RawPayloadNotFoundError,
    SourceIdentityMismatchError,
)
from app.services.ingestion_attempts import IngestionAttemptService
from app.services.ingress_contracts import (
    UnsupportedIngressContractError,
    get_contract_json_schema,
)
from app.services.provider_work import ProviderWorkDrainingError, ProviderWorkError
from app.services.scheduler_control import (
    SchedulerControlLaneError,
    SchedulerControlNotFoundError,
    SchedulerControlScopeError,
    deployment_ready,
    get_scheduler_control,
    poll_scheduler_control,
    scheduler_dataset_keys,
)
from app.services.slot_identity import CanonicalSlotId
from app.services.symbol_change_list import submit_symbol_changes
from app.services.universe_refresh import owning_refresh
from app.utils import utc_now

router = APIRouter()
# A run reports at most this many distinct DQ error types.
DQ_ERROR_TYPES_LIMIT = 32

router.include_router(provider_work_router)
logger = logging.getLogger(__name__)


def _full_market_source_scope(
    db: AsyncSession, provider: str | None = None
) -> tuple[str, list[str] | None]:
    authenticated_provider = db.info.get("source_name")
    if not isinstance(authenticated_provider, str) or not authenticated_provider:
        raise HTTPException(status_code=403, detail="Source provider identity unavailable")
    if provider is not None and provider != authenticated_provider:
        raise HTTPException(status_code=403, detail="Source provider scope mismatch")
    datasets = db.info.get("allowed_datasets")
    if datasets is not None and not isinstance(datasets, list):
        raise HTTPException(status_code=403, detail="Source dataset scope unavailable")
    return authenticated_provider, datasets


def _full_market_http_error(exc: FullMarketError) -> HTTPException:
    # Codes a Fetcher acts on; every other refusal keeps its message.
    if exc.code in {CALENDAR_UNPUBLISHED, DATED_UNIVERSE_REQUIRED, "no_data_not_corroborated"}:
        return HTTPException(status_code=exc.status_code, detail={"code": exc.code})
    return HTTPException(status_code=exc.status_code, detail=str(exc))


def _source_dataset_scope(db: AsyncSession) -> tuple[str, list[str]]:
    """Current acquisition requires an explicit supported provider/dataset scope."""
    from app.services.source_clients import PROVIDER_DATASET_SCOPE

    provider, datasets = _full_market_source_scope(db)
    expected = PROVIDER_DATASET_SCOPE.get(provider)
    if (
        expected is None
        or not isinstance(datasets, list)
        or not datasets
        or any(not isinstance(key, str) or key not in expected for key in datasets)
        or len(datasets) != len(set(datasets))
    ):
        raise HTTPException(status_code=403, detail="Source acquisition dataset scope denied")
    return provider, datasets


def _acquisition_source_scope(db: AsyncSession) -> tuple[str, list[str]]:
    """The credential's datasets its provider acquires daily.

    A credential may also cover feeds that only accept historical deliveries (#852);
    daily acquisition, its schedule and its control never see them.
    """
    from app.services.source_clients import PROVIDER_ACQUISITION_SCOPE

    provider, datasets = _source_dataset_scope(db)
    acquired = set(PROVIDER_ACQUISITION_SCOPE.get(provider, ()))
    datasets = [key for key in datasets if key in acquired]
    if not datasets:
        raise HTTPException(status_code=403, detail="Source acquisition dataset scope denied")
    return provider, datasets


@router.get(
    "/execution-config",
    response_model=ExecutionConfigResponse,
    summary="Get execution config / 取得執行設定",
)
async def get_execution_config(
    query: Annotated[ExecutionConfigQuery, Query()],
    response: Response,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> ExecutionConfigResponse:
    provider, datasets = _acquisition_source_scope(db)
    try:
        snapshot = execution_config(provider, datasets, query.execution_profile)
    except ValueError:
        raise HTTPException(status_code=503, detail="Execution configuration unavailable")
    response.headers["Cache-Control"] = "no-store"
    return snapshot


@router.post(
    "/full-market/readiness",
    summary="Report Full market readiness / 回報 Full market 就緒狀態",
)
async def report_full_market_readiness(
    body: ReadinessReport,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> dict:
    try:
        return await report_readiness(db, body)
    except AdmissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get(
    "/full-market/authorization",
    summary="Get Full market acquisition authorization / 取得 Full market 抓取授權",
)
async def full_market_authorization(
    response: Response,
    consumer: Literal["full_market", "maintenance"] = "full_market",
    execution_profile: ExecutionProfile = "full_market",
    declaration_sha256: str = "",
    runtime_id: str = "",
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> dict:
    provider, _ = _full_market_source_scope(db)
    projection = await admission_projection(db, provider, source=True, profile=execution_profile)
    # A full-market consumer's account authorization is this same projection.
    account = (
        projection
        if consumer == "full_market"
        else await account_authorization(
            db, provider, consumer, declaration_sha256, runtime_id, profile=execution_profile
        )
    )
    checked_at = utc_now()
    _authorization_headers(response, checked_at.isoformat())
    return {
        **projection,
        **account,
        "provider": provider,
        "checked_at": checked_at,
        "lease_expires_at": account.get("daily_runtime_window", {}).get("closes_at"),
        "max_age_seconds": 5,
    }


def _authorization_headers(response: Response, checked_at: str) -> None:
    response.headers["X-FinDB-Acquisition-Checked-At"] = checked_at
    response.headers["Cache-Control"] = "no-store"


@router.get(
    "/scheduler-controls/{scheduler_key}/deployment-readiness",
    response_model=SchedulerDeploymentReadiness,
    summary="Check deployment readiness / 檢查部署就緒狀態",
)
async def scheduler_deployment_readiness(
    scheduler_key: str,
    response: Response,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> SchedulerDeploymentReadiness:
    """Check stopped lanes and pending provider work without reporting a heartbeat.

    唯讀檢查各執行線是否停止及供應商工作是否排空，不回報心跳。
    """
    row = await get_scheduler_control(db, scheduler_key)
    if row is None or not unified_scheduler(scheduler_key):
        raise HTTPException(status_code=404, detail="Scheduler not found")
    try:
        ready = await deployment_ready(db, row)
    except SchedulerControlScopeError as exc:
        raise HTTPException(status_code=403, detail="Source scheduler scope denied") from exc
    response.headers["Cache-Control"] = "no-store"
    return SchedulerDeploymentReadiness(
        provider=row.provider, scheduler_key=scheduler_key, ready=ready, checked_at=utc_now()
    )


@router.get(
    "/scheduler-controls/{scheduler_key}/authorization",
    response_model=AcquisitionAuthorizationResponse,
    summary="Get scheduler acquisition authorization / 取得排程抓取授權",
)
async def scheduler_acquisition_authorization(
    scheduler_key: str,
    response: Response,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> AcquisitionAuthorizationResponse:
    row = await get_scheduler_control(db, scheduler_key)
    if row is None:
        raise HTTPException(status_code=404, detail="scheduler not found")
    provider, allowed = _acquisition_source_scope(db)
    datasets = scheduler_dataset_keys(row)
    if not datasets or row.provider != provider or not set(datasets) <= set(allowed):
        raise HTTPException(status_code=403, detail="Source scheduler scope denied")
    acquisition_allowed = row.desired_state == "running"
    if unified_scheduler(scheduler_key):
        current = await account_authorization(db, provider, "full_market", "", "")
        acquisition_allowed = acquisition_allowed and current["acquisition_allowed"]
    checked_at = utc_now()
    _authorization_headers(response, checked_at.isoformat())
    return AcquisitionAuthorizationResponse(
        acquisition_allowed=acquisition_allowed,
        provider=provider,
        checked_at=checked_at,
        scheduler_key=scheduler_key,
        dataset_keys=datasets,
    )


@router.post(
    "/historical-backfills/{item_id}/authorization",
    response_model=AcquisitionAuthorizationResponse,
    summary="Authorize historical backfill acquisition / 授權歷史回補抓取",
)
async def historical_acquisition_authorization(
    item_id: UUID,
    body: HistoricalAcquisitionRequest,
    response: Response,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> AcquisitionAuthorizationResponse:
    provider, datasets = _source_dataset_scope(db)
    try:
        allowed, checked_at, expires_at, request_id, dataset_key = await authorize_item(
            db, item_id, provider=provider, allowed_datasets=datasets, lease_token=body.lease_token
        )
    except HistoricalBackfillError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _authorization_headers(response, checked_at.isoformat())
    return AcquisitionAuthorizationResponse(
        acquisition_allowed=allowed,
        provider=provider,
        checked_at=checked_at,
        lease_expires_at=expires_at,
        item_id=item_id,
        request_id=request_id,
        dataset_key=dataset_key,
    )


@router.get(
    "/full-market/enrollment-verification",
    response_model=EnrollmentVerification,
    summary="Verify Full market enrollment / 驗證 Full market enrollment",
)
async def full_market_enrollment_verification(
    enrollment_id: UUID,
    source_client_id: UUID,
    declaration_sha256: str = Query(pattern=r"^[0-9a-f]{64}$"),
    runtime_id: str = Query(min_length=1, max_length=200),
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> EnrollmentVerification:
    try:
        return await verify_enrollment(
            db,
            enrollment_id=enrollment_id,
            source_client_id=source_client_id,
            declaration_sha256=declaration_sha256,
            runtime_id=runtime_id,
        )
    except AdmissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post(
    "/universes",
    response_model=UniverseReleaseResponse,
    summary="Submit a universe / 提交名單",
)
async def submit_universe_endpoint(
    body: UniverseSubmitRequest,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> UniverseReleaseResponse:
    _, datasets = _full_market_source_scope(db, body.provider)
    try:
        return await submit_universe(
            db,
            body,
            allowed_datasets=datasets,
            # An Owner-requested refresh that owns the provider approves its own release.
            manual_refresh=await owning_refresh(
                db, provider=body.provider, dataset_key=body.dataset_key
            ),
        )
    except FullMarketError as exc:
        raise _full_market_http_error(exc) from exc


@router.post(
    "/symbol-changes",
    response_model=SymbolChangeListResponse,
    summary="Submit listed symbol changes / 提交清單上的代號變更",
)
async def submit_symbol_changes_endpoint(
    body: SymbolChangeListRequest,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> SymbolChangeListResponse:
    _, datasets = _full_market_source_scope(db, body.provider)
    try:
        result = await submit_symbol_changes(db, body, allowed_datasets=datasets)
    except FullMarketError as exc:
        raise _full_market_http_error(exc) from exc
    await db.commit()
    return result


@router.get(
    "/universes",
    response_model=UniverseListResponse,
    summary="List universe releases / 列出名單版本",
)
async def list_universes_endpoint(
    dataset_key: str,
    as_of: date | None = None,
    execution_profile: ExecutionProfile = "full_market",
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> UniverseListResponse:
    provider, datasets = _full_market_source_scope(db)
    try:
        return await list_universes(
            db,
            dataset_key=dataset_key,
            provider=provider,
            allowed_datasets=datasets,
            as_of=as_of,
            profile=execution_profile,
        )
    except FullMarketError as exc:
        raise _full_market_http_error(exc) from exc


@router.get(
    "/universes/{release_id}",
    response_model=UniverseReleaseDetailResponse,
    summary="Get a universe release / 取得名單版本",
)
async def get_universe_endpoint(
    release_id: UUID,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> UniverseReleaseDetailResponse:
    provider, datasets = _full_market_source_scope(db)
    try:
        return await get_universe(db, release_id, provider=provider, allowed_datasets=datasets)
    except FullMarketError as exc:
        raise _full_market_http_error(exc) from exc


@router.post(
    "/delivery-plans",
    response_model=DeliveryPlanResponse | CalendarSkipResponse,
    summary="Create a delivery plan / 建立交付計畫",
)
async def create_delivery_plan_endpoint(
    body: DeliveryPlanCreateRequest,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> DeliveryPlanResponse | CalendarSkipResponse:
    _, datasets = _full_market_source_scope(db, body.provider)
    try:
        return await create_plan(db, body, allowed_datasets=datasets)
    except FullMarketError as exc:
        raise _full_market_http_error(exc) from exc


@router.get(
    "/delivery-plans/{plan_id}",
    response_model=DeliveryPlanResponse,
    summary="Get a delivery plan / 取得交付計畫",
)
async def get_delivery_plan_endpoint(
    plan_id: UUID,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> DeliveryPlanResponse:
    provider, datasets = _full_market_source_scope(db)
    try:
        return await get_plan(db, plan_id, provider=provider, allowed_datasets=datasets)
    except FullMarketError as exc:
        raise _full_market_http_error(exc) from exc


@router.get(
    "/delivery-plans",
    summary="List delivery plans / 列出交付計畫",
)
async def list_delivery_plans_endpoint(
    dataset_key: str,
    execution_profile: ExecutionProfile = "full_market",
    start_date: date | None = None,
    end_date: date | None = None,
    limit: int = 100,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> dict:
    provider, datasets = _full_market_source_scope(db)
    if not datasets or dataset_key not in datasets:
        raise HTTPException(status_code=403, detail="Source dataset scope denied")
    if not 1 <= limit <= 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")
    stmt = select(DailyDeliveryPlan).where(
        DailyDeliveryPlan.dataset_key == dataset_key,
        DailyDeliveryPlan.provider == provider,
        DailyDeliveryPlan.execution_profile == execution_profile,
    )
    if start_date is not None:
        stmt = stmt.where(DailyDeliveryPlan.trade_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(DailyDeliveryPlan.trade_date <= end_date)
    plans = (
        await db.scalars(stmt.order_by(DailyDeliveryPlan.trade_date.desc()).limit(limit))
    ).all()
    responses = [
        await get_plan(db, plan.plan_id, provider=provider, allowed_datasets=datasets)
        for plan in plans
    ]
    return {"data": [response.model_dump(mode="json") for response in responses]}


@router.post(
    "/delivery-plans/{plan_id}/outcomes",
    response_model=DeliverySummaryResponse,
    summary="Record a delivery outcome / 記錄交付結果",
)
async def record_delivery_outcome_endpoint(
    plan_id: UUID,
    body: DeliveryOutcomeRequest,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
) -> DeliverySummaryResponse:
    provider, datasets = _full_market_source_scope(db)
    try:
        return await record_outcome(db, plan_id, body, provider=provider, allowed_datasets=datasets)
    except FullMarketError as exc:
        raise _full_market_http_error(exc) from exc


@router.post(
    "/historical-backfills/claim",
    response_model=HistoricalBackfillClaimResponse,
    summary="Claim a historical backfill item / 認領歷史回補項目",
)
async def claim_historical_backfill_item(
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
):
    """Lease one safe date for the authenticated provider without exposing credentials.

    為已認證的供應商租用一個安全日期，不揭露任何憑證。
    """
    provider = db.info.get("source_name")
    if not isinstance(provider, str) or not provider:
        raise HTTPException(status_code=403, detail="Source provider identity unavailable")
    datasets = db.info.get("allowed_datasets")
    if datasets is not None and not isinstance(datasets, list):
        raise HTTPException(status_code=403, detail="Source dataset scope unavailable")
    try:
        item = await claim_next_item(db, provider=provider, allowed_datasets=datasets)
        # A Full release cohort is re-read from its immutable release and verified;
        # a selecting current-release request hands the date only its members.
        snapshot = (
            await frozen_cohort(db, item)
            if item is not None and eod_cohort(item.request)
            else item.request.universe_snapshot
            if item is not None
            else None
        )
        if item is not None and snapshot is not None and month_request(item.request):
            # A month also learns which of its days each member already has (#731).
            snapshot = {
                **snapshot,
                "month": {
                    **snapshot["month"],
                    "stored": await stored_month_days(db, item, snapshot["members"]),
                },
            }
    except (HistoricalBackfillConflictError, ProviderWorkError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HistoricalBackfillError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await db.commit()
    if item is None:
        return HistoricalBackfillClaimResponse()
    return HistoricalBackfillClaimResponse(
        item_id=item.item_id,
        request_id=item.request_id,
        request_key=item.request.request_key,
        provider=item.request.provider,
        dataset_key=item.request.dataset_key,
        market=item.request.market,
        trade_date=item.trade_date,
        lease_token=item.lease_token,
        lease_expires_at=item.lease_expires_at,
        universe_snapshot=snapshot,
    )


@router.post(
    "/historical-backfills/{item_id}/complete",
    response_model=HistoricalBackfillClaimResponse,
    summary="Complete a historical backfill item / 完成歷史回補項目",
)
async def complete_historical_backfill_item(
    item_id: UUID,
    body: HistoricalBackfillItemUpdateRequest,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
):
    provider = db.info.get("source_name")
    if not isinstance(provider, str) or not provider:
        raise HTTPException(status_code=403, detail="Source provider identity unavailable")
    if body.status in {"completed", "partial"} and (body.failure_code or body.failure_message):
        raise HTTPException(status_code=422, detail="completed item cannot include failure details")
    try:
        item = await complete_item(
            db,
            item_id,
            provider=provider,
            outcome=body.status,
            lease_token=body.lease_token,
            run_id=body.run_id,
            failure_code=body.failure_code,
            failure_message=body.failure_message,
            result_evidence=body.result_evidence.model_dump(mode="json")
            if body.result_evidence
            else None,
        )
    except ProviderWorkDrainingError as exc:
        await db.commit()
        raise HTTPException(status_code=409, detail={"code": exc.code}) from exc
    except (HistoricalBackfillConflictError, ProviderWorkError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HistoricalBackfillValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HistoricalBackfillError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    # Completion is audited as a provider-system action, never as a credential value.
    from app.api.deps import AdminPrincipal
    from app.services.admin_audit import record_admin_audit

    await record_admin_audit(
        db,
        AdminPrincipal("system", provider, provider, "operator"),
        action="complete",
        resource_type="historical_backfill",
        resource_id=str(item.request_id),
        details={
            "item_id": str(item.item_id),
            "status": item.status,
            "trade_date": item.trade_date.isoformat(),
        },
    )
    return HistoricalBackfillClaimResponse(
        item_id=item.item_id,
        request_id=item.request_id,
        request_key=item.request.request_key,
        provider=item.request.provider,
        dataset_key=item.request.dataset_key,
        market=item.request.market,
        trade_date=item.trade_date,
    )


@router.get(
    "/contracts/{schema_id}/versions/{schema_version}",
    summary="Get an ingress contract schema / 取得 ingress contract schema",
)
async def get_ingress_contract_schema(
    schema_id: str,
    schema_version: int,
    _api_key: str = Depends(verify_source_api_key),
) -> dict[str, Any]:
    """Publish one immutable, machine-readable ingress JSON Schema.

    發布一份不可變、機器可讀的 ingress JSON Schema。
    """
    try:
        return get_contract_json_schema(schema_id, schema_version)
    except UnsupportedIngressContractError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


@router.post(
    "/scheduler-controls/{scheduler_key}/poll",
    response_model=SchedulerControlPollResponse,
    summary="Poll a scheduler control / 輪詢排程控制",
)
async def poll_scheduler(
    scheduler_key: str,
    body: SchedulerControlPollRequest,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
):
    """Return desired state and record a provider-scoped scheduler heartbeat.

    回傳期望狀態，並記錄此供應商範圍內的排程 heartbeat。
    """
    try:
        row, server_time = await poll_scheduler_control(
            db,
            scheduler_key=scheduler_key,
            observed_state=body.observed_state,
            cycle_started_at=body.cycle_started_at,
            cycle_completed_at=body.cycle_completed_at,
            last_error=body.last_error,
            lane=body.lane,
        )
    except SchedulerControlNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Scheduler not found") from exc
    except SchedulerControlScopeError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SchedulerControlLaneError as exc:
        # Same status as a provider work claim for a lane the catalog lacks.
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return SchedulerControlPollResponse(
        scheduler_key=row.scheduler_key,
        provider=row.provider,
        dataset_keys=scheduler_dataset_keys(row),
        slot_id=cast(CanonicalSlotId, row.slot_id),
        scheduled_local_time=row.scheduled_local_time,
        timezone=row.timezone,
        desired_state=cast(Literal["running", "stopped"], row.desired_state),
        revision=row.revision,
        server_time=server_time,
    )


def _ingress_error_response(
    attempt_id: UUID | None,
    *,
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = IngressErrorResponse(
        attempt_id=attempt_id,
        error=IngressErrorDetail(code=code, message=message),
    )
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(mode="json"),
        headers=headers,
    )


@router.post(
    "/ingest",
    response_model=CanonicalIngestResponse,
    status_code=http_status.HTTP_202_ACCEPTED,
    responses={
        400: {"model": IngressErrorResponse, "description": "Bad Request\n\n請求格式錯誤。"},
        403: {"model": IngressErrorResponse, "description": "Forbidden\n\n沒有權限。"},
        409: {"model": IngressErrorResponse, "description": "Conflict\n\n與既有狀態衝突。"},
        422: {
            "model": IngressErrorResponse,
            "description": "Unprocessable Content\n\n內容無法處理。",
        },
        500: {
            "model": IngressErrorResponse,
            "description": "Internal Server Error\n\n伺服器內部錯誤。",
        },
        503: {
            "model": IngressErrorResponse,
            "description": "Service Unavailable\n\n服務暫時無法使用。",
        },
    },
    summary="Ingest a canonical contract / 寫入 canonical contract",
)
async def ingest_canonical_contract(
    request: Request,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
):
    """Accept a provider-neutral, explicitly versioned ingress contract.

    接收供應商中立、明確標示版本的 ingress contract。
    """
    raw_body = await request.body()
    work_header = request.headers.get("X-FinDB-Work-Id")
    if work_header:
        try:
            db.info["provider_work"] = {
                "work_id": UUID(work_header),
                "generation": int(request.headers["X-FinDB-Work-Generation"]),
                "token": UUID(request.headers["X-FinDB-Work-Token"]),
                "member_key": request.headers["X-FinDB-Work-Member"],
            }
        except (ValueError, KeyError):
            raise HTTPException(
                status_code=422, detail="provider work headers are invalid"
            ) from None
    try:
        result = await accept_canonical_ingest(db, raw_body)
    except (OperationalError, DBAPIError):
        logger.exception("Database unavailable while creating ingestion attempt")
        return _ingress_error_response(
            None,
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            code="DATABASE_UNAVAILABLE",
            message="Ingestion is temporarily unavailable",
            headers={"Retry-After": "30"},
        )
    except CanonicalIngestRejectionError as exc:
        return _ingress_error_response(
            exc.attempt_id,
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            headers=exc.headers,
        )

    return CanonicalIngestResponse(
        attempt_id=result.attempt_id,
        run_id=result.run_id,
        status=result.run_status,
        schema_id=result.request.schema_id,
        schema_version=result.request.schema_version,
        message=(
            "Duplicate idempotency_key, returning existing run"
            if result.is_duplicate
            else "Data received, processing queued"
        ),
    )


@router.get(
    "/attempts/{attempt_id}",
    response_model=IngestionAttemptResponse,
    summary="Get an ingestion attempt / 取得導入嘗試",
)
async def get_ingestion_attempt(
    attempt_id: UUID,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
):
    """Return one canonical ingestion attempt in the caller's ownership scope.

    回傳呼叫者所屬範圍內的一筆 canonical 導入嘗試。
    """
    attempt = await IngestionAttemptService(db).get(attempt_id)
    if attempt is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Ingestion attempt {attempt_id} not found",
        )
    return IngestionAttemptResponse.model_validate(attempt)


@router.get(
    "/runs/{run_id}",
    response_model=RunStatusResponse,
    summary="Get run status / 取得 run 狀態",
)
async def get_run_status(
    run_id: UUID,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
):
    """Get the status of an ingestion run.

    取得資料匯入執行狀態。
    """
    ingestion = IngestionService(db)
    run = await ingestion.get_run_status(run_id)
    if not run:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )

    return RunStatusResponse(
        run_id=run.run_id,
        dataset_key=run.dataset_key,
        schema_id=run.schema_id,
        schema_version=run.schema_version,
        status=run.status,
        started_at=run.started_at,
        completed_at=run.completed_at,
        total_records=run.total_records,
        success_records=run.success_records,
        failed_records=run.failed_records,
        error_message=run.error_message,
        failure_code=RunFailureCode(run.failure_code) if run.failure_code else None,
        attempt_count=run.attempt_count,
        max_attempts=run.max_attempts,
        next_retry_at=run.next_retry_at,
        precedence_rejected=await ingestion.single_row_precedence_rejected(run),
        dq_error_types=list(
            (
                await db.scalars(
                    select(DQIssue.issue_type)
                    .where(DQIssue.run_id == run.run_id, DQIssue.severity == "error")
                    .distinct()
                    .order_by(DQIssue.issue_type)
                    .limit(DQ_ERROR_TYPES_LIMIT)
                )
            ).all()
        ),
    )


@router.post(
    "/runs/{run_id}/rerun",
    response_model=IngestResponse,
    status_code=202,
    summary="Rerun from the raw payload / 從原始 payload 重跑",
)
async def rerun_from_raw(
    run_id: UUID,
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
):
    """Requeue a retained, versioned contract payload for normalization.

    將仍保存、帶版本的 contract payload 重新排入標準化。
    """
    try:
        new_run_id, run_status, _, _ = await IngestionService(db).rerun_from_raw(run_id)
        return IngestResponse(
            success=True,
            run_id=new_run_id,
            status=run_status,
            message=f"Rerun durably queued from raw payload {run_id}",
        )
    except RawPayloadNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DatasetNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except DatasetInactiveError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (DatasetAccessDeniedError, SourceIdentityMismatchError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OperationalError, DBAPIError):
        logger.exception("Database unavailable while accepting rerun")
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ingestion is temporarily unavailable",
            headers={"Retry-After": "30"},
        ) from None
    except Exception as exc:
        logger.exception("Unexpected rerun error (run_id=%s)", run_id)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Rerun failed due to internal server error",
        ) from exc


@router.get(
    "/datasets",
    response_model=DatasetListResponse,
    summary="List datasets / 列出資料集",
)
async def list_datasets(
    _api_key: str = Depends(verify_source_api_key),
    db: AsyncSession = Depends(get_db),
):
    """List the active datasets in this Source credential's scope.

    列出此 Source credential 範圍內啟用中的資料集。
    """
    datasets = await IngestionService(db).list_datasets()
    return DatasetListResponse(
        success=True,
        data=[
            DatasetInfo(
                dataset_key=ds.dataset_key,
                name=ds.name,
                description=ds.description,
                asset_class=ds.asset_class,
                market=ds.market,
                frequency=ds.frequency,
                is_active=ds.is_active,
                schema_id=(ds.config or {}).get("schema_id"),
                accepted_schema_versions=(ds.config or {}).get("accepted_schema_versions", []),
                current_schema_version=(ds.config or {}).get("current_schema_version"),
                schema_enforcement=(ds.config or {}).get("schema_enforcement"),
            )
            for ds in datasets
        ],
    )
