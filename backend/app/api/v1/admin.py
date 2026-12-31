"""
Admin API 端點。
提供 canonical 層資料的人工修正與資料品質問題處理能力。
"""

from base64 import b64decode
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from typing import Literal, Optional, cast
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    AdminPrincipal,
    enforce_admin_login_rate_limit,
    get_admin_break_glass_api_key,
    request_client_ip,
    require_operator,
    require_owner,
    require_viewer,
    secret_equals,
    verify_admin_api_key,
)
from app.config import get_settings
from app.dependencies import get_db
from app.execution_profiles import ExecutionProfile, unified_scheduler
from app.models.canonical import (
    CalendarImportBatch,
    CalendarMarket,
    CalendarYearRevision,
    SymbolChange,
)
from app.models.raw import RawMarketPayload
from app.models.registry import (
    AdminSession,
    AdminUser,
    APIKey,
    DailyDeliveryPlan,
    IngestionRun,
    SourceClient,
)
from app.schemas.admin import (
    AdminDeliverySummaryResponse,
    AdminUserCreateRequest,
    AdminUserEnvelope,
    AdminUserListResponse,
    AdminUserResponse,
    AdminUserUpdateRequest,
    APIKeyCreateRequest,
    APIKeyCreateResponse,
    APIKeyLimitsUpdateRequest,
    APIKeyListResponse,
    APIKeyResponse,
    BootstrapRequest,
    BulkRerunResponse,
    CacheTriggerResponse,
    CalendarApplyRequest,
    CalendarCsvPreviewRequest,
    CalendarDayInput,
    CalendarImportResponse,
    CalendarJsonPreviewRequest,
    CalendarManagedDayResponse,
    CalendarMarketRequest,
    CalendarMarketResponse,
    CalendarMutationRequest,
    CalendarPreviewResponse,
    CalendarPublishRequest,
    CalendarRevisionResponse,
    CalendarRollbackRequest,
    CalendarYearResponse,
    ChangePasswordRequest,
    CompletenessResponse,
    CorrectionListResponse,
    CorrectionResponse,
    CredentialCreateRequest,
    CredentialCreateResponse,
    CredentialListResponse,
    CredentialOverviewResponse,
    CredentialResponse,
    DeliveryPlanDatasetsResponse,
    DeliveryPlanListResponse,
    DQIssueListResponse,
    DQIssueResponse,
    HistoricalBackfillCreateRequest,
    HistoricalBackfillItemListResponse,
    HistoricalBackfillItemResponse,
    HistoricalBackfillPreviewDay,
    HistoricalBackfillPreviewMonth,
    HistoricalBackfillPreviewRequest,
    HistoricalBackfillPreviewResponse,
    HistoricalBackfillRequestListResponse,
    HistoricalBackfillRequestResponse,
    HistoricalBackfillScopeListResponse,
    HistoricalBackfillScopeResponse,
    InstrumentCacheDocument,
    InstrumentCacheItem,
    InstrumentCacheItemPatchRequest,
    InstrumentCacheItemUpdateResponse,
    InstrumentCacheReplaceRequest,
    InstrumentCacheWriteResponse,
    LoginRequest,
    MarketFreshnessListResponse,
    MarketFreshnessResponse,
    MissingDeliveryAlertListResponse,
    MissingDeliveryAlertResponse,
    PaginatedDeliveryPlanListResponse,
    PasswordResetRequest,
    PatchEODRequest,
    PatchEODResponse,
    ProviderWorkCutoverRequest,
    QueueHealthResponse,
    RawPayloadListResponse,
    RawPayloadResponse,
    ResolveDQIssueRequest,
    ResolveDQIssueResponse,
    SchedulerControlListResponse,
    SchedulerControlMutationResponse,
    SchedulerControlResponse,
    SchedulerControlUpdateRequest,
    SessionResponse,
    SourceClientCreateRequest,
    SourceClientCreateResponse,
    SourceClientListResponse,
    SourceClientResponse,
    SuccessResponse,
    SymbolChangeCandidateConfirmRequest,
    SymbolChangeCandidateConfirmResponse,
    SymbolChangeCandidateDismissRequest,
    SymbolChangeCandidateListResponse,
    SymbolChangeCandidateResponse,
    SymbolChangeCandidateStatus,
    SymbolChangeCreateRequest,
    SymbolChangeListResponse,
    SymbolChangeResponse,
    SymbolChangeRetireRequest,
    UniverseFeedListResponse,
    UniverseFeedResponse,
    UniverseRefreshRequest,
    UniverseRefreshResponse,
    UniverseReleaseAdminResponse,
    UniverseReleaseDiffResponse,
    UniverseReleaseListResponse,
)
from app.schemas.common import PaginationInfo
from app.schemas.full_market import (
    UniversePublishRequest,
    UniverseReleaseResponse,
)
from app.schemas.source import IngestResponse
from app.services.admin import (
    AlreadyResolvedError,
    InvalidCorrectionError,
    NoChangesError,
    RecordNotFoundError,
    list_corrections,
    list_dq_issues,
    patch_eod_record,
    present_correction_actor,
    resolve_dq_issue,
)
from app.services.admin_audit import record_admin_audit
from app.services.admin_identity import (
    PASSWORD_CHANGE_FAILED_ACTION,
    active_owner_count,
    authenticate_user,
    create_user,
    issue_session,
    lock_admin_identity,
    revoke_session,
    revoke_session_after_password_failures,
    set_password,
    temporary_password,
    update_user,
    verify_password,
)
from app.services.api_keys import (
    create_api_key,
    list_api_keys,
    revoke_api_key,
    rotate_api_key,
    update_api_key_limits,
)
from app.services.calendar_management import (
    CalendarError,
    RevisionConflictError,
    _apply_rows,
    apply_preview,
    clone_with_day_change,
    create_preview,
    latest_revision,
    parse_twse_csv,
    publish_revision,
    revision_days,
    rollback_revision,
)
from app.services.complement_backfill import pending_complement_plans
from app.services.credentials import (
    credential_overview,
    list_credentials,
    present_api_key,
    present_source,
)
from app.services.delivery_monitor import list_missing_delivery_alerts
from app.services.delivery_plan_queries import (
    apply_complement_wait,
    list_delivery_plans,
    list_plan_datasets,
)
from app.services.full_market import (
    FullMarketError,
    publish_universe,
    reconcile_plan,
)
from app.services.historical_backfill import (
    HistoricalBackfillConflictError,
    HistoricalBackfillError,
    list_enabled_scopes,
)
from app.services.historical_backfill import (
    cancel_request as cancel_historical_backfill,
)
from app.services.historical_backfill import (
    create_request as create_historical_backfill,
)
from app.services.historical_backfill import (
    list_request_items as list_historical_backfill_items,
)
from app.services.historical_backfill import (
    list_request_summaries as list_historical_backfill_summaries,
)
from app.services.historical_backfill import (
    preview_member_counts as preview_historical_members,
)
from app.services.historical_backfill import (
    preview_month_request as preview_month_backfill,
)
from app.services.historical_backfill import (
    preview_request as preview_historical_backfill,
)
from app.services.hk_t3_status import assess as assess_hk_t3
from app.services.ingestion import IngestionService, RawPayloadNotFoundError
from app.services.instrument_cache import (
    InstrumentCacheItemNotFoundError,
    InstrumentCacheNotFoundError,
    InstrumentCacheValidationError,
    read_instrument_cache,
    replace_instrument_cache,
    update_instrument_cache_item,
)
from app.services.market_freshness import list_market_freshness
from app.services.normalization_queue import queue_health
from app.services.scheduler_control import (
    SchedulerControlNotFoundError,
    SchedulerControlRevisionConflictError,
    SchedulerControlStartBlockedError,
    list_scheduler_controls,
    present_admin_scheduler_control,
    present_admin_scheduler_controls,
    update_scheduler_desired_state,
)
from app.services.security_events import record_admin_session_revoked
from app.services.slot_identity import normalize_slot_id
from app.services.source_clients import (
    SourceProviderScopeError,
    create_source_client,
    list_source_clients,
    revoke_source_client,
    rotate_source_client,
)
from app.services.symbol_change_candidates import (
    CandidateView,
    confirm_candidate,
    dismiss_candidate,
    get_candidate,
    list_candidates,
    suggested_evidence,
)
from app.services.symbol_changes import (
    SymbolChangeConflictError,
    SymbolChangeError,
    SymbolChangeNotFoundError,
    create_symbol_change,
    list_symbol_changes,
    refresh_affected_plans,
    retire_symbol_change,
)
from app.services.universe_queries import get_universe_release_diff, list_universe_releases
from app.services.universe_refresh import (
    UniverseRefreshError,
    list_feeds,
    present_refresh,
    request_refresh,
)
from app.utils import utc_now
from app.vocabulary import normalize_market
from scripts.generate_instrument_cache import main as run_cache_generation

router = APIRouter()


@router.get("/provider-work", summary="Get provider work queue / 取得供應商工作佇列")
async def provider_work_queue(
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> dict:
    from app.services.provider_work import projection

    return {"data": await projection(db)}


@router.post("/provider-work/cutover", summary="Apply provider work cutover / 套用供應商工作切換")
async def provider_work_cutover(
    body: ProviderWorkCutoverRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> dict:
    from app.services.provider_work import ProviderWorkError, apply_cutover

    try:
        await apply_cutover(db, body.model_dump(mode="json"))
    except ProviderWorkError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await record_admin_audit(
        db,
        principal,
        action="cutover",
        resource_type="provider_work",
        resource_id=body.environment,
        details=body.model_dump(mode="json"),
    )
    await db.commit()
    return {"success": True, "environment": body.environment}


@router.get(
    "/universes",
    response_model=UniverseReleaseListResponse,
    summary="List universe releases / 列出名單版本",
)
async def list_full_market_universes(
    universe_status: Literal["candidate", "published"] | None = Query(None, alias="status"),
    dataset_key: str | None = Query(None, min_length=1, max_length=50),
    provider: str | None = Query(None, min_length=1, max_length=50),
    effective_date: date | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> UniverseReleaseListResponse:
    """List universe candidates or published releases without mutating governance state.

    列出候選或已發布的名單版本，不變更治理狀態。
    """
    rows, total = await list_universe_releases(
        db,
        status=universe_status,
        dataset_key=dataset_key,
        provider=provider,
        effective_date=effective_date,
        page=page,
        page_size=page_size,
    )
    return UniverseReleaseListResponse(
        data=[UniverseReleaseAdminResponse.model_validate(row) for row in rows],
        pagination=PaginationInfo(
            page=page,
            page_size=page_size,
            total_records=total,
            total_pages=(total + page_size - 1) // page_size if total else 0,
        ),
    )


@router.get(
    "/universes/feeds",
    response_model=UniverseFeedListResponse,
    summary="List universe feeds / 列出名單 feed",
)
async def list_full_market_universe_feeds(
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> UniverseFeedListResponse:
    """Each refreshable feed with its published release and latest manual refresh.

    每條可更新名單的 feed，以及其已發布的名單版本與最近一次手動更新。
    """
    return UniverseFeedListResponse(
        data=[UniverseFeedResponse.model_validate(row) for row in await list_feeds(db)]
    )


@router.post(
    "/universes/refresh",
    response_model=UniverseRefreshResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request universe refresh / 要求更新名單",
)
async def request_full_market_universe_refresh(
    body: UniverseRefreshRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> UniverseRefreshResponse:
    """Queue one universe refresh; its release is published as approved by this Owner.

    排入一次名單更新；產生的名單版本視為由此 Owner 核准並發布。
    """
    try:
        work = await request_refresh(
            db,
            provider=body.provider,
            dataset_key=body.dataset_key,
            note=body.evidence_note,
            principal=principal,
        )
    except UniverseRefreshError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await record_admin_audit(
        db,
        principal,
        action="request_refresh",
        resource_type="universe",
        resource_id=str(work.work_id),
        details={
            "provider": work.provider,
            "dataset_key": work.dataset_key,
            "evidence_note": body.evidence_note,
            "approves_release": True,
        },
        commit=False,
    )
    await db.commit()
    return UniverseRefreshResponse.model_validate(present_refresh(work))


@router.get(
    "/universes/{release_id}/diff",
    response_model=UniverseReleaseDiffResponse,
    summary="Get universe release diff / 取得名單版本差異",
)
async def get_full_market_universe_diff(
    release_id: UUID,
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> UniverseReleaseDiffResponse:
    """Compare one release with the latest applicable published release.

    比較一個名單版本與最新適用的已發布名單版本。
    """
    response = await get_universe_release_diff(db, release_id)
    if response is None:
        raise HTTPException(status_code=404, detail="Universe release not found")
    return UniverseReleaseDiffResponse.model_validate(response)


@router.post(
    "/universes/{release_id}/publish",
    response_model=UniverseReleaseResponse,
    summary="Publish universe release / 發布名單版本",
)
async def publish_full_market_universe(
    release_id: UUID,
    body: UniversePublishRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> UniverseReleaseResponse:
    try:
        response = await publish_universe(db, release_id, body, actor=str(principal))
    except FullMarketError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await record_admin_audit(
        db,
        principal,
        action="publish",
        resource_type="universe_release",
        resource_id=str(release_id),
        details={
            "first_baseline_approved": body.first_baseline_approved,
            "threshold_exception_approved": body.threshold_exception_approved,
            "evidence_note": body.evidence_note,
        },
        commit=False,
    )
    await db.commit()
    return response


@router.post(
    "/feeds/{dataset_key}/activate", summary="Activate feed (retired) / 啟用 feed（已退役）"
)
@router.post(
    "/feeds/{dataset_key}/deactivate", summary="Deactivate feed (retired) / 停用 feed（已退役）"
)
async def retired_full_market_feed_action(
    dataset_key: str,
    principal: AdminPrincipal = Depends(require_owner),
) -> dict:
    raise HTTPException(
        status_code=410,
        detail={
            "code": "feed_activation_retired",
            "guidance": "Publish the official baseline, then PATCH /admin/schedulers/{scheduler_key} with desired_state and expected_revision.",
        },
    )


@router.get(
    "/delivery-plans/datasets",
    response_model=DeliveryPlanDatasetsResponse,
    summary="List delivery plan datasets / 列出有交付計畫的資料集",
)
async def list_full_market_plan_datasets(
    execution_profile: ExecutionProfile = "full_market",
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> DeliveryPlanDatasetsResponse:
    return DeliveryPlanDatasetsResponse(
        data=await list_plan_datasets(db, profile=execution_profile)
    )


@router.get(
    "/delivery-plans",
    response_model=PaginatedDeliveryPlanListResponse | DeliveryPlanListResponse,
    summary="List delivery plans / 列出交付計畫",
)
async def list_full_market_delivery_plans(
    execution_profile: ExecutionProfile = "full_market",
    dataset_key: str | None = None,
    trade_date: date | None = None,
    limit: int | None = Query(default=None, ge=1, le=100),
    page: int | None = Query(default=None, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=100),
    summary_only: bool = Query(default=False),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> DeliveryPlanListResponse | PaginatedDeliveryPlanListResponse:
    """List plans; ``summary_only`` returns stored counts without member keys or gaps.

    列出交付計畫；``summary_only`` 只回傳已儲存的計數，不含成員 key 與缺口。
    """
    if limit is not None and (page is not None or page_size is not None):
        raise HTTPException(status_code=422, detail="limit cannot be combined with page/page_size")
    return await list_delivery_plans(
        db,
        profile=execution_profile,
        dataset_key=dataset_key,
        trade_date=trade_date,
        limit=limit,
        page=page,
        page_size=page_size,
        summary_only=summary_only,
    )


@router.get(
    "/completeness",
    response_model=CompletenessResponse,
    summary="Get completeness matrix / 取得資料完整性矩陣",
)
async def get_completeness_matrix(
    execution_profile: ExecutionProfile = "full_market",
    date_from: date | None = None,
    date_to: date | None = None,
    dataset_key: str | None = Query(default=None, min_length=1, max_length=50),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> CompletenessResponse:
    """Each full-market feed by exchange-local trade date, from stored counts only.

    依交易所當地交易日列出每條 Full market feed，只讀取已儲存的計數。
    """
    from app.services.completeness_matrix import CompletenessRangeError, completeness_matrix

    try:
        return await completeness_matrix(
            db,
            date_from=date_from,
            date_to=date_to,
            dataset_key=dataset_key,
            profile=execution_profile,
        )
    except CompletenessRangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


GAP_PAGE_LIMIT = 1000


@router.get(
    "/delivery-plans/{plan_id}/summary",
    response_model=AdminDeliverySummaryResponse,
    summary="Get delivery plan summary / 取得交付計畫摘要",
)
async def get_full_market_delivery_summary(
    plan_id: UUID,
    gap_status: list[Literal["missing", "blocked", "unavailable", "pending_t3", "actionable"]]
    | None = Query(default=None),
    gap_page: int = Query(default=1, ge=1),
    gap_page_size: int = Query(default=GAP_PAGE_LIMIT, ge=1, le=GAP_PAGE_LIMIT),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> AdminDeliverySummaryResponse:
    """The only Admin read that classifies a plan's members; the Dashboard loads it on demand.

    Gaps can be filtered by status and paged; `gaps_total` counts the filtered gaps.

    唯一會分類交付計畫成員的 Admin 讀取；Dashboard 需要時才載入。

    缺口可依狀態篩選並分頁；`gaps_total` 是篩選後的缺口數。
    """
    now = utc_now()
    row = (
        await db.execute(
            select(
                DailyDeliveryPlan, DailyDeliveryPlan.plan_id.in_(pending_complement_plans(now))
            ).where(DailyDeliveryPlan.plan_id == plan_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Delivery plan not found")
    plan, pending = row
    summary = await reconcile_plan(db, plan, now=now, gap_limit=None)
    retry = await assess_hk_t3(db, plan, summary, now)
    scheduled = apply_complement_wait(plan, summary, pending, retry)
    wanted = set(gap_status or ())
    gaps = [
        gap
        for gap in summary.gaps
        if not wanted
        or gap.get("status") in wanted
        or ("pending_t3" in wanted and gap.get("t3_pending"))
        or (
            "actionable" in wanted
            and gap.get("status") != "unavailable"
            and not gap.get("t3_pending")
        )
    ]
    start = (gap_page - 1) * gap_page_size
    return AdminDeliverySummaryResponse(
        **summary.model_dump(exclude={"gaps", "unlisted"}),
        gaps=gaps[start : start + gap_page_size],
        gaps_total=len(gaps),
        hk_t3=retry,
        complement_at=scheduled,
        unlisted=summary.unlisted[:GAP_PAGE_LIMIT],
    )


settings = get_settings()


@router.post(
    "/historical-backfills",
    response_model=HistoricalBackfillRequestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Create historical backfill / 建立歷史回補",
)
async def create_historical_backfill_endpoint(
    body: HistoricalBackfillCreateRequest,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Queue immutable, calendar-gated work; Fetcher performs acquisition.

    On a feed that selects members (every feed but TAIFEX futures) a date fetches
    only its gaps by default, the chosen ``symbols``, or with ``member_scope=all``
    every member; a date left with none ends ``skipped_no_members`` without
    provider work.

    排入不可變且受交易日曆把關的工作；由 Fetcher 執行抓取。

    可選成員的 feed（TAIFEX 期貨以外）每個日期預設只抓缺口，也可只抓指定的 ``symbols``，
    或以 ``member_scope=all`` 抓全部成員；沒有成員可抓的日期記為 ``skipped_no_members``，不排入抓取。
    """
    try:
        row, duplicate = await create_historical_backfill(
            db,
            provider=body.provider,
            dataset_key=body.dataset_key,
            start_date=body.start_date,
            end_date=body.end_date,
            request_key=body.request_key,
            created_by=api_key.display_name,
            symbols=body.symbols,
            member_scope=body.member_scope,
            granularity=body.granularity,
        )
    except HistoricalBackfillConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HistoricalBackfillError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not duplicate:
        await record_admin_audit(
            db,
            api_key,
            action="create",
            resource_type="historical_backfill",
            resource_id=str(row.request_id),
            details={
                "provider": row.provider,
                "dataset_key": row.dataset_key,
                "request_key": row.request_key,
                **({"symbols": body.symbols} if body.symbols else {}),
                **({"member_scope": body.member_scope} if body.member_scope else {}),
                **({"granularity": body.granularity} if body.granularity != "date" else {}),
            },
        )
    else:
        await db.commit()
    return HistoricalBackfillRequestResponse.model_validate(row)


@router.get(
    "/historical-backfills/scopes",
    response_model=HistoricalBackfillScopeListResponse,
    summary="List historical backfill scopes / 列出可歷史回補的範圍",
)
async def historical_backfill_scopes_endpoint(
    _api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    scopes = await list_enabled_scopes(db)
    return HistoricalBackfillScopeListResponse(
        data=[
            HistoricalBackfillScopeResponse(
                provider=provider, dataset_key=dataset_key, market=market, executable=executable
            )
            for provider, dataset_key, market, executable in scopes
        ]
    )


@router.post(
    "/historical-backfills/preview",
    response_model=HistoricalBackfillPreviewResponse,
    summary="Preview historical backfill / 預覽歷史回補",
)
async def preview_historical_backfill_endpoint(
    body: HistoricalBackfillPreviewRequest,
    _api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    if body.granularity == "month":
        market, scope_reason, months = await preview_month_backfill(
            db,
            provider=body.provider,
            dataset_key=body.dataset_key,
            start_date=body.start_date,
            end_date=body.end_date,
            symbols=body.symbols,
        )
        return HistoricalBackfillPreviewResponse(
            provider=body.provider,
            dataset_key=body.dataset_key,
            market=market,
            scope_valid=scope_reason is None,
            scope_reason=scope_reason,
            days=[],
            months=[
                HistoricalBackfillPreviewMonth(month=first, days=count, members=members)
                for first, count, members in months
            ],
        )
    market, scope_reason, days = await preview_historical_backfill(
        db,
        provider=body.provider,
        dataset_key=body.dataset_key,
        start_date=body.start_date,
        end_date=body.end_date,
        symbols=body.symbols,
        member_scope=body.member_scope,
    )
    members = await preview_historical_members(
        db,
        provider=body.provider.lower(),
        dataset_key=body.dataset_key,
        days=[value for value, valid, _ in days if valid],
        symbols=body.symbols,
        member_scope=body.member_scope,
    )
    return HistoricalBackfillPreviewResponse(
        provider=body.provider,
        dataset_key=body.dataset_key,
        market=market,
        scope_valid=scope_reason is None,
        scope_reason=scope_reason,
        days=[
            HistoricalBackfillPreviewDay(
                trade_date=value, valid=valid, reason=reason, members=members.get(value)
            )
            for value, valid, reason in days
        ],
    )


def _pagination(page: int, page_size: int, total: int) -> PaginationInfo:
    return PaginationInfo(
        page=page,
        page_size=page_size,
        total_records=total,
        total_pages=(total + page_size - 1) // page_size if total else 0,
    )


@router.get(
    "/historical-backfills",
    response_model=HistoricalBackfillRequestListResponse,
    summary="List historical backfills / 列出歷史回補",
)
async def list_historical_backfill_endpoint(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    include_items: bool = Query(default=True),
    _api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Requests with item counts; items carry summary fields only, never evidence.

    列出回補請求與其項目數；項目只含摘要欄位，從不含證據。
    """
    rows, total = await list_historical_backfill_summaries(
        db, page=page, page_size=page_size, include_items=include_items
    )
    return HistoricalBackfillRequestListResponse(
        data=[
            HistoricalBackfillRequestResponse(
                **{
                    name: getattr(row, name)
                    for name in HistoricalBackfillRequestResponse.model_fields
                    if name not in {"items", "item_counts"}
                },
                items=[HistoricalBackfillItemResponse(**item) for item in items],
                item_counts=counts,
            )
            for row, counts, items in rows
        ],
        pagination=_pagination(page, page_size, total),
    )


@router.get(
    "/historical-backfills/{request_id}/items",
    response_model=HistoricalBackfillItemListResponse,
    summary="List historical backfill items / 列出歷史回補項目",
)
async def list_historical_backfill_items_endpoint(
    request_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    include_evidence: bool = Query(default=False),
    _api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """One request's items by trade date; calendar snapshot and evidence only on request.

    依交易日列出單一請求的項目；交易日曆快照與證據只在要求時回傳。
    """
    result = await list_historical_backfill_items(
        db, request_id, page=page, page_size=page_size, include_evidence=include_evidence
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Historical backfill request not found")
    items, total = result
    return HistoricalBackfillItemListResponse(
        data=[HistoricalBackfillItemResponse(**item) for item in items],
        pagination=_pagination(page, page_size, total),
    )


@router.post(
    "/historical-backfills/{request_id}/cancel",
    response_model=HistoricalBackfillRequestResponse,
    summary="Cancel historical backfill / 取消歷史回補",
)
async def cancel_historical_backfill_endpoint(
    request_id: UUID,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    try:
        row = await cancel_historical_backfill(db, request_id, actor=api_key.display_name)
    except HistoricalBackfillConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HistoricalBackfillError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await record_admin_audit(
        db,
        api_key,
        action="cancel",
        resource_type="historical_backfill",
        resource_id=str(request_id),
    )
    return HistoricalBackfillRequestResponse.model_validate(row)


def _symbol_change_response(row: SymbolChange) -> SymbolChangeResponse:
    return SymbolChangeResponse(
        change_id=row.change_id,
        market=row.predecessor.market,
        asset_class=row.predecessor.asset_class,
        old_symbol=row.predecessor.symbol,
        old_instrument_id=row.predecessor_id,
        new_symbol=row.successor.symbol,
        new_instrument_id=row.successor_id,
        effective_date=row.effective_date,
        evidence=row.evidence,
        created_by=row.created_by,
        created_at=row.created_at,
        retired_by=row.retired_by,
        retired_at=row.retired_at,
        retired_reason=row.retired_reason,
    )


def _symbol_change_http_error(exc: SymbolChangeError) -> HTTPException:
    if isinstance(exc, SymbolChangeNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, SymbolChangeConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


@router.get(
    "/symbol-changes",
    response_model=SymbolChangeListResponse,
    summary="List symbol changes / 列出改代號紀錄",
)
async def list_symbol_changes_endpoint(
    market: str | None = Query(None, min_length=2, max_length=10),
    symbol: str | None = Query(
        None,
        min_length=1,
        max_length=50,
        description="Match the old or the new symbol.\n\n比對舊代號或新代號。",
    ),
    include_retired: bool = Query(
        False, description="Include retired records.\n\n包含已撤銷的紀錄。"
    ),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> SymbolChangeListResponse:
    try:
        rows = await list_symbol_changes(
            db, market=market, symbol=symbol, include_retired=include_retired
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return SymbolChangeListResponse(data=[_symbol_change_response(row) for row in rows])


@router.post(
    "/symbol-changes",
    response_model=SymbolChangeResponse,
    status_code=201,
    summary="Record a symbol change / 登記改代號",
)
async def create_symbol_change_endpoint(
    body: SymbolChangeCreateRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> SymbolChangeResponse:
    """Record that an instrument trades under a new symbol from a date.

    Both symbols must already be instruments of the market; neither is changed.
    Daily plans that froze the old symbol on or after the date are reclassified.

    登記某個標的自某日起改用新代號交易。兩個代號都必須已是該市場的標的，兩者都不會被修改。
    生效日起凍結了舊代號的 daily plan 會重新分類。
    """
    try:
        row = await create_symbol_change(
            db,
            market=body.market,
            asset_class=body.asset_class,
            old_symbol=body.old_symbol,
            new_symbol=body.new_symbol,
            effective_date=body.effective_date,
            evidence=body.evidence,
            actor=principal.display_name,
        )
    except SymbolChangeError as exc:
        await db.rollback()
        raise _symbol_change_http_error(exc) from exc
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response = _symbol_change_response(row)
    refreshed = await refresh_affected_plans(db, row)
    await record_admin_audit(
        db,
        principal,
        action="create",
        resource_type="symbol_change",
        resource_id=str(row.change_id),
        details={**response.model_dump(mode="json"), "refreshed_plans": refreshed},
    )
    return response


@router.post(
    "/symbol-changes/{change_id}/retire",
    response_model=SymbolChangeResponse,
    summary="Retire a symbol change / 撤銷改代號紀錄",
)
async def retire_symbol_change_endpoint(
    change_id: UUID,
    body: SymbolChangeRetireRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> SymbolChangeResponse:
    try:
        row = await retire_symbol_change(
            db, change_id, reason=body.reason, actor=principal.display_name
        )
    except SymbolChangeError as exc:
        await db.rollback()
        raise _symbol_change_http_error(exc) from exc
    response = _symbol_change_response(row)
    refreshed = await refresh_affected_plans(db, row)
    await record_admin_audit(
        db,
        principal,
        action="retire",
        resource_type="symbol_change",
        resource_id=str(change_id),
        details={"reason": row.retired_reason, "refreshed_plans": refreshed},
    )
    return response


def _candidate_response(view: CandidateView) -> SymbolChangeCandidateResponse:
    row = view.candidate
    return SymbolChangeCandidateResponse(
        candidate_id=row.candidate_id,
        market=row.market,
        asset_class=row.asset_class,
        exchange=row.exchange,
        old_symbol=row.old_symbol,
        new_symbol=row.new_symbol,
        old_name=row.old_name,
        new_name=row.new_name,
        effective_date=row.effective_date,
        provider=row.provider,
        dataset_key=row.dataset_key,
        detected_at=row.detected_at,
        status=cast(SymbolChangeCandidateStatus, row.status),
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        decision_note=row.decision_note,
        change_id=row.change_id,
        old_instrument_id=view.old_instrument_id,
        new_instrument_id=view.new_instrument_id,
        recorded_change_id=view.recorded_change_id,
        suggested_evidence=suggested_evidence(row),
    )


@router.get(
    "/symbol-change-candidates",
    response_model=SymbolChangeCandidateListResponse,
    summary="List symbol change candidates / 列出改代號候選",
)
async def list_symbol_change_candidates_endpoint(
    status: SymbolChangeCandidateStatus = Query(
        "open", description="Candidates of this status.\n\n要列出的候選狀態。"
    ),
    include_recorded: bool = Query(
        False,
        description=(
            "Include open candidates a live record already links."
            "\n\n包含已有有效紀錄連結的待決候選。"
        ),
    ),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> SymbolChangeCandidateListResponse:
    """Listings that look like they only changed their symbol, newest first.

    A candidate is found when a release is published: a symbol left and another
    joined on the same exchange, as the same class, under the same security name.
    At most 200 are listed.

    看起來只改了代號的標的，由新到舊。名單發布時，若有代號被移除、另一個代號在同一交易所以相同類別與
    證券名稱加入，就列為候選。最多列出 200 筆。
    """
    views = await list_candidates(db, status=status, include_recorded=include_recorded)
    return SymbolChangeCandidateListResponse(data=[_candidate_response(view) for view in views])


@router.post(
    "/symbol-change-candidates/{candidate_id}/confirm",
    response_model=SymbolChangeCandidateConfirmResponse,
    summary="Confirm a symbol change candidate / 確認改代號候選",
)
async def confirm_symbol_change_candidate_endpoint(
    candidate_id: UUID,
    body: SymbolChangeCandidateConfirmRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> SymbolChangeCandidateConfirmResponse:
    """Record the candidate's change from its effective date with the Owner's evidence.

    Both symbols must already be instruments. Daily plans that froze the old
    symbol on or after the date are reclassified, as for a record made directly.

    以候選的生效日與 Owner 提供的依據登記改代號。兩個代號都必須已是 instrument。生效日起凍結了舊代號的
    daily plan 會重新分類，和直接登記相同。
    """
    try:
        row, change = await confirm_candidate(
            db, candidate_id, evidence=body.evidence, actor=principal.display_name
        )
    except SymbolChangeError as exc:
        await db.rollback()
        raise _symbol_change_http_error(exc) from exc
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    change_response = _symbol_change_response(change)
    refreshed = await refresh_affected_plans(db, change)
    await record_admin_audit(
        db,
        principal,
        action="create",
        resource_type="symbol_change",
        resource_id=str(change.change_id),
        details={
            **change_response.model_dump(mode="json"),
            "refreshed_plans": refreshed,
            "candidate_id": str(row.candidate_id),
        },
    )
    return SymbolChangeCandidateConfirmResponse(
        candidate=_candidate_response(await get_candidate(db, candidate_id)),
        change=change_response,
    )


@router.post(
    "/symbol-change-candidates/{candidate_id}/dismiss",
    response_model=SymbolChangeCandidateResponse,
    summary="Dismiss a symbol change candidate / 駁回改代號候選",
)
async def dismiss_symbol_change_candidate_endpoint(
    candidate_id: UUID,
    body: SymbolChangeCandidateDismissRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> SymbolChangeCandidateResponse:
    """Set a candidate aside with the reason; the same pair is not offered again.

    附理由駁回候選；同一組代號之後不會再列出。
    """
    try:
        row = await dismiss_candidate(
            db, candidate_id, reason=body.reason, actor=principal.display_name
        )
    except SymbolChangeError as exc:
        await db.rollback()
        raise _symbol_change_http_error(exc) from exc
    await record_admin_audit(
        db,
        principal,
        action="dismiss",
        resource_type="symbol_change_candidate",
        resource_id=str(candidate_id),
        details={
            "old_symbol": row.old_symbol,
            "new_symbol": row.new_symbol,
            "reason": row.decision_note,
        },
    )
    return _candidate_response(await get_candidate(db, candidate_id))


def _calendar_revision_response(row: CalendarYearRevision) -> CalendarRevisionResponse:
    return CalendarRevisionResponse(
        market=row.market,
        year=row.year,
        revision=row.revision,
        status=row.status,
        expected_days=row.expected_days,
        actual_days=row.actual_days,
        timezone=row.timezone,
        source_kind=row.source_kind,
        source_filename=row.source_filename,
        published_at=row.published_at,
        updated_at=row.updated_at,
        coverage_complete=row.actual_days == row.expected_days,
    )


def _session_response(user: AdminUser, session: AdminSession, token: str) -> SessionResponse:
    return SessionResponse(
        access_token=token,
        expires_at=session.expires_at,
        user=AdminUserResponse.model_validate(user),
    )


@router.post(
    "/auth/bootstrap",
    response_model=SessionResponse,
    summary="Bootstrap the first Owner / 建立第一位 Owner",
)
async def bootstrap_admin(
    body: BootstrapRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Create the first Owner only, authorized by the break-glass key.

    只建立第一位 Owner，以 break-glass key 授權。
    """
    supplied = request.headers.get(settings.API_KEY_HEADER)
    if supplied and request.headers.get("authorization"):
        raise HTTPException(status_code=400, detail="Provide exactly one admin credential")
    expected = get_admin_break_glass_api_key()
    if not supplied:
        raise HTTPException(status_code=401, detail="Missing break-glass credential")
    if not expected or not secret_equals(supplied, expected):
        raise HTTPException(status_code=403, detail="Invalid break-glass credential")
    await lock_admin_identity(db)
    if (
        await active_owner_count(db)
        or (await db.execute(select(AdminUser.user_id).limit(1))).first()
    ):
        await db.rollback()
        raise HTTPException(status_code=409, detail="Admin bootstrap is already complete")
    try:
        user = await create_user(
            db,
            username=body.username,
            display_name=body.display_name,
            password=body.password,
            role="owner",
            commit=False,
        )
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Username already exists")
    session, token = await issue_session(db, user, commit=False)
    await record_admin_audit(
        db,
        AdminPrincipal(
            "break_glass",
            sha256(supplied.encode("utf-8")).hexdigest()[:12],
            "break-glass",
            "owner",
        ),
        action="bootstrap",
        resource_type="admin_user",
        resource_id=str(user.user_id),
    )
    return _session_response(user, session, token)


@router.post("/auth/login", response_model=SessionResponse, summary="Log in / 登入")
async def login_admin(
    body: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    enforce_admin_login_rate_limit(request, body.username)
    user = await authenticate_user(db, body.username, body.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    session, token = await issue_session(db, user)
    return _session_response(user, session, token)


@router.get(
    "/auth/me",
    response_model=AdminUserResponse,
    summary="Get current Admin user / 取得目前的 Admin 使用者",
)
async def get_current_admin(
    principal: AdminPrincipal = Depends(verify_admin_api_key),
    db: AsyncSession = Depends(get_db),
):
    if principal.actor_type != "user" or principal.actor_id is None:
        raise HTTPException(status_code=403, detail="User session required")
    user = await db.get(AdminUser, UUID(principal.actor_id))
    if user is None:
        raise HTTPException(status_code=404, detail="Admin user not found")
    return AdminUserResponse.model_validate(user)


@router.post("/auth/logout", response_model=SuccessResponse, summary="Log out / 登出")
async def logout_admin(
    principal: AdminPrincipal = Depends(verify_admin_api_key),
    db: AsyncSession = Depends(get_db),
):
    if principal.session_id:
        await revoke_session(db, UUID(principal.session_id))
    return SuccessResponse()


@router.get(
    "/schedulers",
    response_model=SchedulerControlListResponse,
    summary="List scheduler controls / 列出排程控制",
)
async def list_schedulers(
    execution_profile: ExecutionProfile | None = Query(default=None),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """List durable scheduler state for Dashboard and operations tooling.

    列出持久保存的排程狀態，供 Dashboard 與維運工具使用。
    """
    rows = [
        row
        for row in await list_scheduler_controls(db)
        if execution_profile is None or unified_scheduler(row.scheduler_key)
    ]
    return SchedulerControlListResponse(
        data=[
            SchedulerControlResponse(**item)
            for item in await present_admin_scheduler_controls(db, rows)
        ]
    )


@router.patch(
    "/schedulers/{scheduler_key}",
    response_model=SchedulerControlMutationResponse,
    summary="Update scheduler control / 更新排程控制",
)
async def patch_scheduler(
    scheduler_key: str,
    body: SchedulerControlUpdateRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
):
    """Change desired scheduler state with optimistic revision control.

    以樂觀的 revision 控制變更排程的期望狀態。
    """
    try:
        row = await update_scheduler_desired_state(
            db,
            scheduler_key=scheduler_key,
            desired_state=body.desired_state,
            expected_revision=body.expected_revision,
            principal=principal,
        )
    except SchedulerControlNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Scheduler not found") from exc
    except SchedulerControlRevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SchedulerControlStartBlockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "scheduler_start_blocked", "start_blockers": exc.blockers},
        ) from exc
    return SchedulerControlMutationResponse(
        data=SchedulerControlResponse(**await present_admin_scheduler_control(db, row))
    )


@router.post(
    "/auth/change-password", response_model=SuccessResponse, summary="Change password / 變更密碼"
)
async def change_admin_password(
    body: ChangePasswordRequest,
    request: Request,
    principal: AdminPrincipal = Depends(verify_admin_api_key),
    db: AsyncSession = Depends(get_db),
):
    if principal.actor_type != "user" or principal.actor_id is None:
        raise HTTPException(status_code=403, detail="User session required")
    user = await db.get(AdminUser, UUID(principal.actor_id))
    if user is None:
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if not verify_password(user.password_hash, body.current_password):
        if principal.session_id is not None:
            # A stolen session must not get unlimited guesses at the current password.
            await record_admin_audit(
                db,
                principal,
                action=PASSWORD_CHANGE_FAILED_ACTION,
                resource_type="admin_session",
                resource_id=principal.session_id,
                commit=False,
            )
            if await revoke_session_after_password_failures(
                db,
                UUID(principal.session_id),
                max_failures=settings.ADMIN_PASSWORD_CHANGE_MAX_FAILURES,
            ):
                record_admin_session_revoked(
                    "change_password_failures",
                    session_id=principal.session_id,
                    endpoint=request.url.path,
                    client_ip=request_client_ip(request),
                )
                raise HTTPException(
                    status_code=401,
                    detail="Too many incorrect current passwords; session revoked",
                )
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    await set_password(db, user, body.new_password, must_change=False, commit=False)
    await record_admin_audit(
        db,
        principal,
        action="change_password",
        resource_type="admin_user",
        resource_id=str(user.user_id),
    )
    return SuccessResponse()


@router.get(
    "/users", response_model=AdminUserListResponse, summary="List Admin users / 列出 Admin 使用者"
)
async def list_admin_users(
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
):
    rows = list((await db.execute(select(AdminUser).order_by(AdminUser.username))).scalars().all())
    return AdminUserListResponse(data=[AdminUserResponse.model_validate(row) for row in rows])


@router.post(
    "/users", response_model=AdminUserEnvelope, summary="Create Admin user / 建立 Admin 使用者"
)
async def create_admin_user(
    body: AdminUserCreateRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
):
    plaintext = body.password or temporary_password()
    try:
        row = await create_user(
            db,
            username=body.username,
            display_name=body.display_name,
            password=plaintext,
            role=body.role,
            must_change_password=body.must_change_password or body.password is None,
            commit=False,
        )
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Username already exists")
    await record_admin_audit(
        db,
        principal,
        action="create",
        resource_type="admin_user",
        resource_id=str(row.user_id),
        details={"role": row.role},
    )
    return AdminUserEnvelope(
        data=AdminUserResponse.model_validate(row),
        temporary_password=plaintext if body.password is None else None,
    )


@router.patch(
    "/users/{user_id}",
    response_model=AdminUserEnvelope,
    summary="Update Admin user / 更新 Admin 使用者",
)
async def update_admin_user(
    user_id: UUID,
    body: AdminUserUpdateRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
):
    row = await db.get(AdminUser, user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Admin user not found")
    try:
        row = await update_user(
            db,
            row,
            display_name=body.display_name,
            role=body.role,
            is_active=body.is_active,
            commit=False,
        )
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    await record_admin_audit(
        db,
        principal,
        action="update",
        resource_type="admin_user",
        resource_id=str(row.user_id),
        details=body.model_dump(exclude_none=True),
    )
    return AdminUserEnvelope(data=AdminUserResponse.model_validate(row))


@router.post(
    "/users/{user_id}/reset-password",
    response_model=AdminUserEnvelope,
    summary="Reset Admin user password / 重設 Admin 使用者密碼",
)
async def reset_admin_user_password(
    user_id: UUID,
    body: PasswordResetRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
):
    row = await db.get(AdminUser, user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Admin user not found")
    plaintext = body.password or temporary_password()
    row = await set_password(db, row, plaintext, must_change=True, commit=False)
    await record_admin_audit(
        db,
        principal,
        action="reset_password",
        resource_type="admin_user",
        resource_id=str(row.user_id),
    )
    return AdminUserEnvelope(
        data=AdminUserResponse.model_validate(row),
        temporary_password=plaintext,
    )


@router.get(
    "/credentials", response_model=CredentialListResponse, summary="List credentials / 列出憑證"
)
async def list_credentials_endpoint(
    kind: Optional[Literal["source", "serve", "admin"]] = None,
    credential_status: Optional[Literal["active", "expiring", "expired", "revoked"]] = Query(
        None, alias="status"
    ),
    owner: Optional[str] = None,
    principal: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    rows = await list_credentials(db, kind=kind, status=credential_status, owner=owner)
    return CredentialListResponse(data=rows)


@router.get(
    "/credentials/overview",
    response_model=CredentialOverviewResponse,
    summary="Get credentials overview / 取得憑證總覽",
)
async def credentials_overview_endpoint(
    principal: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    return CredentialOverviewResponse(**await credential_overview(db))


@router.post(
    "/credentials", response_model=CredentialCreateResponse, summary="Create credential / 建立憑證"
)
async def create_credential_endpoint(
    body: CredentialCreateRequest,
    principal: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    if body.kind == "admin" and principal.role != "owner":
        raise HTTPException(status_code=403, detail="Owner role required for Admin credentials")
    if body.kind == "source":
        if not body.name or not body.owner or not body.source_name:
            raise HTTPException(
                status_code=422,
                detail="Source credentials require name, owner, and source_name",
            )
        try:
            source_row, plaintext = await create_source_client(
                db,
                name=body.name,
                owner=body.owner,
                description=body.description,
                source_name=body.source_name,
                allowed_datasets=body.allowed_datasets,
                rate_limit_requests=body.rate_limit_requests,
                rate_limit_window=body.rate_limit_window,
                expires_at=body.expires_at,
                commit=False,
            )
        except SourceProviderScopeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        data = present_source(source_row)
        resource_id = str(source_row.client_id)
    else:
        if not body.owner:
            raise HTTPException(status_code=422, detail="Serve/Admin credentials require owner")
        api_key_row, plaintext = await create_api_key(
            db,
            owner=body.owner,
            tier=body.tier,
            scopes=body.scopes or (["serve"] if body.kind == "serve" else ["admin"]),
            rate_limit_requests=body.rate_limit_requests,
            rate_limit_window=body.rate_limit_window,
            page_size_limit=body.page_size_limit,
            intraday_download_daily_limit=body.intraday_download_daily_limit,
            kind=body.kind,
            name=body.name,
            description=body.description,
            role=body.role or ("viewer" if body.kind == "admin" else None),
            expires_at=body.expires_at,
            commit=False,
        )
        data = present_api_key(api_key_row)
        resource_id = str(api_key_row.key_id)
    await record_admin_audit(
        db,
        principal,
        action="create",
        resource_type=f"{body.kind}_credential",
        resource_id=resource_id,
    )
    return CredentialCreateResponse(api_key=plaintext, data=data)


@router.post(
    "/credentials/{kind}/{credential_id}/rotate",
    response_model=CredentialCreateResponse,
    summary="Rotate credential / 輪替憑證",
)
async def rotate_credential_endpoint(
    kind: Literal["source", "serve", "admin"],
    credential_id: UUID,
    principal: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    if kind == "admin" and principal.role != "owner":
        raise HTTPException(status_code=403, detail="Owner role required for Admin credentials")
    if kind == "source":
        source = await db.get(SourceClient, credential_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Credential not found")
        try:
            rotated_source, plaintext = await rotate_source_client(db, source, commit=False)
        except SourceProviderScopeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        data = present_source(rotated_source)
        rotated_id = str(rotated_source.client_id)
    else:
        key = await db.get(APIKey, credential_id)
        if key is None or key.kind != kind:
            raise HTTPException(status_code=404, detail="Credential not found")
        rotated_key, plaintext = await rotate_api_key(db, key, commit=False)
        data = present_api_key(rotated_key)
        rotated_id = str(rotated_key.key_id)
    await record_admin_audit(
        db,
        principal,
        action="rotate",
        resource_type=f"{kind}_credential",
        resource_id=rotated_id,
        details={"rotated_from_id": str(credential_id)},
    )
    return CredentialCreateResponse(api_key=plaintext, data=data)


@router.delete(
    "/credentials/{kind}/{credential_id}",
    response_model=CredentialResponse,
    summary="Revoke credential / 撤銷憑證",
)
async def revoke_credential_endpoint(
    kind: Literal["source", "serve", "admin"],
    credential_id: UUID,
    principal: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    if kind == "admin":
        if principal.role != "owner":
            raise HTTPException(status_code=403, detail="Owner role required for Admin credentials")
        if principal.actor_type == "machine" and principal.actor_id == str(credential_id):
            raise HTTPException(status_code=409, detail="Cannot revoke the credential in use")
    if kind == "source":
        revoked_source = await revoke_source_client(db, credential_id, commit=False)
        if revoked_source is None:
            raise HTTPException(status_code=404, detail="Credential not found")
        await record_admin_audit(
            db,
            principal,
            action="revoke",
            resource_type="source_credential",
            resource_id=str(credential_id),
        )
        return present_source(revoked_source)
    api_key_row = await db.get(APIKey, credential_id)
    if api_key_row is None or api_key_row.kind != kind:
        raise HTTPException(status_code=404, detail="Credential not found")
    revoked_key = await revoke_api_key(db, credential_id, commit=False)
    if revoked_key is None:
        raise HTTPException(status_code=404, detail="Credential not found")
    await record_admin_audit(
        db,
        principal,
        action="revoke",
        resource_type=f"{kind}_credential",
        resource_id=str(credential_id),
    )
    return present_api_key(revoked_key)


@router.post(
    "/source-clients",
    response_model=SourceClientCreateResponse,
    summary="Create Source client / 建立 Source client",
)
async def create_source_client_endpoint(
    body: SourceClientCreateRequest,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Create a provider identity; the plaintext key is returned once.

    建立供應商身分；明文 key 只回傳一次。
    """
    try:
        row, plaintext = await create_source_client(
            db,
            name=body.name,
            owner=body.owner,
            description=body.description,
            source_name=body.source_name,
            allowed_datasets=body.allowed_datasets,
            rate_limit_requests=body.rate_limit_requests,
            rate_limit_window=body.rate_limit_window,
            expires_at=body.expires_at,
            commit=False,
        )
    except SourceProviderScopeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Source client conflicts with an existing key")
    await record_admin_audit(
        db,
        api_key,
        action="create",
        resource_type="source_credential",
        resource_id=str(row.client_id),
    )
    return SourceClientCreateResponse(
        api_key=plaintext,
        data=SourceClientResponse.model_validate(row),
    )


@router.get(
    "/source-clients",
    response_model=SourceClientListResponse,
    summary="List Source clients / 列出 Source client",
)
async def list_source_clients_endpoint(
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    rows = await list_source_clients(db)
    return SourceClientListResponse(data=[SourceClientResponse.model_validate(row) for row in rows])


@router.delete(
    "/source-clients/{client_id}",
    response_model=SourceClientResponse,
    summary="Revoke Source client / 撤銷 Source client",
)
async def revoke_source_client_endpoint(
    client_id: UUID,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    row = await revoke_source_client(db, client_id, commit=False)
    if row is None:
        raise HTTPException(status_code=404, detail="Source client not found")
    await record_admin_audit(
        db,
        api_key,
        action="revoke",
        resource_type="source_credential",
        resource_id=str(client_id),
    )
    return SourceClientResponse.model_validate(row)


@router.get(
    "/queue/health",
    response_model=QueueHealthResponse,
    summary="Get queue health / 取得佇列健康狀態",
)
async def queue_health_endpoint(
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """Return DB-authoritative delivery and worker health.

    回傳以資料庫為準的交付與 worker 健康狀態。
    """
    return QueueHealthResponse(**await queue_health(db))


@router.get(
    "/missing-deliveries",
    response_model=MissingDeliveryAlertListResponse,
    summary="List missing-delivery alerts / 列出缺漏交付告警",
)
async def list_missing_deliveries_endpoint(
    execution_profile: ExecutionProfile | None = None,
    alert_status: Optional[Literal["open", "resolved"]] = Query(None, alias="status"),
    dataset_key: Optional[str] = Query(None, min_length=1, max_length=50),
    source: Optional[str] = Query(None, min_length=1, max_length=50),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """List durable missing-delivery alerts without mutating their state.

    列出持久保存的缺漏交付告警，不變更其狀態。
    """
    rows, total = await list_missing_delivery_alerts(
        db,
        profile=execution_profile,
        status=alert_status,
        dataset_key=dataset_key,
        source=source,
        page=page,
        page_size=page_size,
    )
    return MissingDeliveryAlertListResponse(
        data=[MissingDeliveryAlertResponse.model_validate(row) for row in rows],
        pagination=PaginationInfo(
            page=page,
            page_size=page_size,
            total_records=total,
            total_pages=(total + page_size - 1) // page_size if total else 0,
        ),
    )


@router.get(
    "/market-freshness",
    response_model=MarketFreshnessListResponse,
    summary="List market freshness / 列出市場資料新鮮度",
)
async def list_market_freshness_endpoint(
    execution_profile: ExecutionProfile | None = None,
    market: Optional[str] = Query(None, min_length=1, max_length=10),
    slot_id: Optional[str] = Query(None, min_length=1, max_length=50),
    freshness_status: Optional[
        Literal[
            "not_due", "fresh", "partial", "pending_complement", "late", "failed", "never_received"
        ]
    ] = Query(None, alias="status"),
    include_feeds: bool = Query(True),
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """Read the configured market-delivery freshness projection.

    讀取已設定市場交付的資料新鮮度投影。
    """
    try:
        normalized_slot_id = normalize_slot_id(slot_id) if slot_id else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unsupported slot_id") from exc
    rows = await list_market_freshness(
        db,
        market=market,
        slot_id=normalized_slot_id,
        status=freshness_status,
        profile=execution_profile,
    )
    data = []
    for row in rows:
        payload = {
            "market": row.market,
            "scheduler_key": row.scheduler_key,
            "provider": row.provider,
            "dataset_keys": list(row.dataset_keys),
            "markets": list(row.markets),
            "slot_id": row.slot_id,
            "slot_ids": list(row.slot_ids),
            "scheduled_local_time": row.scheduled_local_time,
            "timezone": row.timezone,
            "desired_state": row.desired_state,
            "observed_state": row.observed_state,
            "revision": row.revision,
            "last_heartbeat_at": row.last_heartbeat_at,
            "last_cycle_started_at": row.last_cycle_started_at,
            "last_cycle_completed_at": row.last_cycle_completed_at,
            "last_error": row.last_error,
            "heartbeat_age_seconds": row.heartbeat_age_seconds,
            "configuration_status": row.configuration_status,
            "configuration_errors": list(row.configuration_errors),
            "monitor_kind": row.monitor_kind,
            "execution_profile": row.execution_profile,
            "activation_state": row.activation_state,
            "active_dataset_keys": list(row.active_dataset_keys),
            "pending_feeds": [
                {"dataset_key": feed.dataset_key, "blockers": list(feed.blockers)}
                for feed in row.pending_feeds
            ],
            "status": row.status,
            "expected_data_date": row.expected_data_date,
            "coverage_data_date": row.coverage_data_date,
            "last_fetched_at": row.last_fetched_at,
            "last_successful_update_at": row.last_successful_update_at,
            "last_complete_at": row.last_complete_at,
            "next_scheduled_at": row.next_scheduled_at,
            "feed_count": row.feed_count,
            "fresh_feed_count": row.fresh_feed_count,
            "late_feed_count": row.late_feed_count,
            "overdue": row.overdue,
            "feeds": [
                {
                    "dataset_key": feed.dataset_key,
                    "source": feed.source,
                    "schedule": feed.schedule,
                    "hk_t3": feed.hk_t3,
                    "complement_at": feed.complement_at,
                    "schema_id": feed.schema_id,
                    "schema_version": feed.schema_version,
                    "expected_data_date": feed.expected_data_date,
                    "latest_successful_data_date": feed.latest_successful_data_date,
                    "last_fetched_at": feed.last_fetched_at,
                    "last_completed_at": feed.last_completed_at,
                    "last_run_id": feed.last_run_id,
                    "total_records": feed.total_records,
                    "success_records": feed.success_records,
                    "failed_records": feed.failed_records,
                    "policy_outcome": feed.policy_outcome,
                    "open_missing_delivery_alert": feed.open_missing_delivery_alert,
                    "last_failure_code": feed.last_failure_code,
                    "configuration_error": feed.configuration_error,
                    "runtime_eligible": feed.runtime_eligible,
                    "activation_blockers": list(feed.activation_blockers),
                    "status": feed.status,
                    "overdue": feed.overdue,
                }
                for feed in row.feeds
            ]
            if include_feeds
            else [],
        }
        data.append(MarketFreshnessResponse.model_validate(payload))
    return MarketFreshnessListResponse(data=data)


@router.post(
    "/api-keys",
    response_model=APIKeyCreateResponse,
    summary="Create Serve API key / 建立 Serve API key",
)
async def create_api_key_endpoint(
    body: APIKeyCreateRequest,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Issue a hashed Serve API key. Plaintext is returned once.

    發行以雜湊值儲存的 Serve API key；明文只回傳一次。
    """
    row, plaintext = await create_api_key(
        db,
        owner=body.owner,
        tier=body.tier,
        scopes=body.scopes,
        rate_limit_requests=body.rate_limit_requests,
        rate_limit_window=body.rate_limit_window,
        page_size_limit=body.page_size_limit,
        intraday_download_daily_limit=body.intraday_download_daily_limit,
        name=body.name,
        description=body.description,
        expires_at=body.expires_at,
        commit=False,
    )
    await record_admin_audit(
        db,
        api_key,
        action="create",
        resource_type="serve_credential",
        resource_id=str(row.key_id),
    )
    return APIKeyCreateResponse(api_key=plaintext, data=APIKeyResponse.model_validate(row))


@router.get("/api-keys", response_model=APIKeyListResponse, summary="List API keys / 列出 API key")
async def list_api_keys_endpoint(
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """List API key metadata without hashes or plaintext.

    列出 API key 的中繼資料，不含雜湊值或明文。
    """
    rows = await list_api_keys(db)
    return APIKeyListResponse(data=[APIKeyResponse.model_validate(row) for row in rows])


@router.patch(
    "/api-keys/{key_id}",
    response_model=APIKeyResponse,
    summary="Update Serve API key limits / 修改 Serve API key 限制",
)
async def update_api_key_limits_endpoint(
    key_id: UUID,
    body: APIKeyLimitsUpdateRequest,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Change the rate limit, page-size limit or daily download limit of an active Serve key.

    The key keeps its secret, so clients need no change. Serve reads the limits on every
    request, so they apply at once. The before and after values are written to the admin
    audit.

    修改一把有效 Serve key 的限流、page_size 上限或每日下載額度。Key 的明文不變，用戶端不需更換。
    Serve 每次請求都讀取這些限制，修改後立即生效。修改前後的值寫入 admin audit。
    """
    row = await db.get(APIKey, key_id)
    if row is None or row.kind != "serve":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")
    if row.revoked_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="API key is revoked")
    changes = await update_api_key_limits(
        db, row, body.model_dump(exclude_unset=True), commit=False
    )
    if changes:
        await record_admin_audit(
            db,
            api_key,
            action="update_limits",
            resource_type="serve_credential",
            resource_id=str(key_id),
            details={"changes": changes},
        )
    return APIKeyResponse.model_validate(row)


@router.delete(
    "/api-keys/{key_id}",
    response_model=APIKeyResponse,
    summary="Revoke Serve API key / 撤銷 Serve API key",
)
async def revoke_api_key_endpoint(
    key_id: UUID,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Revoke an API key.

    撤銷一把 API key。
    """
    existing = await db.get(APIKey, key_id)
    if existing is None or existing.kind != "serve":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")
    row = await revoke_api_key(db, key_id, commit=False)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")
    await record_admin_audit(
        db,
        api_key,
        action="revoke",
        resource_type="serve_credential",
        resource_id=str(key_id),
    )
    return APIKeyResponse.model_validate(row)


@router.get(
    "/instrument-cache",
    response_model=InstrumentCacheDocument,
    summary="Get instrument cache / 取得標的快取",
)
async def get_instrument_cache(
    api_key: AdminPrincipal = Depends(require_viewer),
):
    """Return the generated static instrument lookup cache.

    回傳已產生的靜態標的查詢快取。
    """
    try:
        return read_instrument_cache()
    except InstrumentCacheNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InstrumentCacheValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put(
    "/instrument-cache",
    response_model=InstrumentCacheWriteResponse,
    summary="Replace instrument cache / 替換標的快取",
)
async def put_instrument_cache(
    body: InstrumentCacheReplaceRequest,
    api_key: AdminPrincipal = Depends(require_operator),
):
    """Replace instruments.json with a validated, normalized document.

    以已驗證且正規化的文件替換 instruments.json。
    """
    try:
        payload = replace_instrument_cache(body.model_dump(mode="json"))
    except InstrumentCacheValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return InstrumentCacheWriteResponse(
        message="Instrument cache updated successfully",
        data=InstrumentCacheDocument.model_validate(payload),
    )


@router.patch(
    "/instrument-cache/items/{instrument_id}",
    response_model=InstrumentCacheItemUpdateResponse,
    summary="Update instrument cache item / 更新標的快取項目",
)
async def patch_instrument_cache_item(
    instrument_id: str,
    body: InstrumentCacheItemPatchRequest,
    api_key: AdminPrincipal = Depends(require_operator),
):
    """Patch one instrument in the generated instruments.json cache.

    修補產生後 instruments.json 快取中的單一標的。
    """
    try:
        item = update_instrument_cache_item(
            instrument_id,
            body.model_dump(mode="json", exclude_unset=True),
        )
    except InstrumentCacheNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InstrumentCacheItemNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InstrumentCacheValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return InstrumentCacheItemUpdateResponse(
        message="Instrument cache item updated successfully",
        data=InstrumentCacheItem.model_validate(item),
    )


@router.get(
    "/dq-issues", response_model=DQIssueListResponse, summary="List DQ issues / 列出資料品質問題"
)
async def list_dq_issues_endpoint(
    resolved: Optional[bool] = Query(
        None, description="Filter by whether the issue is resolved.\n\n依是否已解決篩選。"
    ),
    instrument_id: Optional[UUID] = Query(
        None, description="Filter by instrument UUID.\n\n依標的 UUID 篩選。"
    ),
    severity: Optional[str] = Query(
        None,
        description="Filter by severity: warning / error.\n\n依嚴重程度篩選：warning / error。",
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=1000),
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """List data quality issues, filterable by resolution status, instrument, or severity.

    列出資料品質問題，可依解決狀態、標的或嚴重程度篩選。
    """
    rows, total = await list_dq_issues(db, resolved, instrument_id, severity, page, page_size)
    total_pages = (total + page_size - 1) // page_size if total else 0
    return DQIssueListResponse(
        data=[DQIssueResponse.model_validate(r) for r in rows],
        pagination=PaginationInfo(
            page=page,
            page_size=page_size,
            total_records=total,
            total_pages=total_pages,
        ),
    )


@router.patch(
    "/eod/{instrument_id}/{trade_date}",
    response_model=PatchEODResponse,
    summary="Correct daily bar / 修正日 K",
)
async def patch_eod(
    instrument_id: UUID,
    trade_date: date,
    body: PatchEODRequest,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Patch the OHLCV fields of a MarketDataEOD record and create an immutable correction audit record.

    修補 MarketDataEOD 紀錄的 OHLCV 欄位，並建立不可變的修正稽核紀錄。
    """
    try:
        correction, eod = await patch_eod_record(db, instrument_id, trade_date, body, api_key)
    except RecordNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except NoChangesError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except InvalidCorrectionError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    return PatchEODResponse(
        correction_id=correction.id,
        record_id=correction.record_id,
        instrument_id=eod.instrument_id,
        trade_date=eod.trade_date,
        message="EOD record corrected successfully",
    )


@router.patch(
    "/dq-issues/{issue_id}/resolve",
    response_model=ResolveDQIssueResponse,
    summary="Resolve DQ issue / 解決資料品質問題",
)
async def resolve_dq_issue_endpoint(
    issue_id: UUID,
    body: ResolveDQIssueRequest,
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Mark a data quality issue resolved with an audit reason and create a correction record.

    以稽核原因將資料品質問題標記為已解決，並建立修正紀錄。
    """
    try:
        correction, issue = await resolve_dq_issue(db, issue_id, body, api_key)
    except RecordNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except AlreadyResolvedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    resolved_at = issue.resolved_at
    if resolved_at is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="DQ issue resolution did not set resolved_at",
        )

    return ResolveDQIssueResponse(
        correction_id=correction.id,
        issue_id=issue.id,
        resolved_at=resolved_at,
        message="DQ issue resolved successfully",
    )


@router.get(
    "/raw-payloads",
    response_model=RawPayloadListResponse,
    summary="List raw payloads / 列出原始 payload",
)
async def list_raw_payloads(
    dataset_key: Optional[str] = Query(
        None, description="Filter by dataset key.\n\n依資料集 key 篩選。"
    ),
    run_id: Optional[UUID] = Query(
        None, description="Filter by ingestion run UUID.\n\n依匯入執行 UUID 篩選。"
    ),
    date_from: Optional[date] = Query(
        None,
        description=(
            "Filter to created_at on or after this date (YYYY-MM-DD, UTC)."
            "\n\n篩選 created_at 大於或等於此日期（YYYY-MM-DD，UTC）。"
        ),
    ),
    date_to: Optional[date] = Query(
        None,
        description=(
            "Filter to created_at on or before this date (YYYY-MM-DD, UTC)."
            "\n\n篩選 created_at 小於或等於此日期（YYYY-MM-DD，UTC）。"
        ),
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    include_payload: bool = Query(
        True,
        description=(
            "Whether to return the full JSONB payload in the list."
            "\n\n是否在列表回傳完整 JSONB payload。"
        ),
    ),
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """List raw market payloads, newest first; filterable by dataset_key, run_id, or date range.

    列出原始市場資料，最新的在前；可依 dataset_key、run_id 或日期區間篩選。
    """
    if include_payload:
        stmt = select(RawMarketPayload)
    else:
        # Keep the list endpoint lightweight for the dashboard.  This is an
        # explicit column projection so PostgreSQL never reads the JSONB
        # payload when callers only need raw metadata.
        stmt = select(
            RawMarketPayload.raw_payload_id,
            RawMarketPayload.idempotency_key,
            RawMarketPayload.run_id,
            RawMarketPayload.dataset_key,
            RawMarketPayload.source,
            RawMarketPayload.schema_id,
            RawMarketPayload.schema_version,
            RawMarketPayload.request_key,
            RawMarketPayload.fetched_at,
            RawMarketPayload.expire_at,
            RawMarketPayload.created_at,
        )
    count_stmt = select(func.count()).select_from(RawMarketPayload)

    if dataset_key:
        stmt = stmt.where(RawMarketPayload.dataset_key == dataset_key)
        count_stmt = count_stmt.where(RawMarketPayload.dataset_key == dataset_key)
    if run_id:
        stmt = stmt.where(RawMarketPayload.run_id == run_id)
        count_stmt = count_stmt.where(RawMarketPayload.run_id == run_id)
    if date_from:
        dt_from = datetime(date_from.year, date_from.month, date_from.day, tzinfo=timezone.utc)
        stmt = stmt.where(RawMarketPayload.created_at >= dt_from)
        count_stmt = count_stmt.where(RawMarketPayload.created_at >= dt_from)
    if date_to:
        dt_to = datetime(date_to.year, date_to.month, date_to.day, tzinfo=timezone.utc) + timedelta(
            days=1
        )
        stmt = stmt.where(RawMarketPayload.created_at < dt_to)
        count_stmt = count_stmt.where(RawMarketPayload.created_at < dt_to)

    total = (await db.execute(count_stmt)).scalar_one()
    result = await db.execute(
        stmt.order_by(RawMarketPayload.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    if include_payload:
        payload_rows = result.scalars().all()
        data = [RawPayloadResponse.model_validate(row) for row in payload_rows]
    else:
        metadata_rows = result.mappings().all()
        data = [
            RawPayloadResponse.model_validate({**dict(row), "payload": None})
            for row in metadata_rows
        ]

    total_pages = (total + page_size - 1) // page_size if total else 0
    return RawPayloadListResponse(
        data=data,
        pagination=PaginationInfo(
            page=page,
            page_size=page_size,
            total_records=total,
            total_pages=total_pages,
        ),
    )


@router.get(
    "/raw-payloads/by-id/{raw_payload_id}",
    response_model=RawPayloadResponse,
    summary="Get raw payload by ID / 依 ID 取得原始 payload",
)
async def get_raw_payload_by_id(
    raw_payload_id: UUID,
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """Get the full raw payload for one raw payload primary key.

    取得指定 raw payload 主鍵的完整原始資料。
    """
    row = await db.get(RawMarketPayload, raw_payload_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Raw payload not found")
    return RawPayloadResponse.model_validate(row)


@router.get(
    "/raw-payloads/{run_id}",
    response_model=RawPayloadResponse,
    summary="Get raw payload by run / 依 run 取得原始 payload",
)
async def get_raw_payload_by_run(
    run_id: UUID,
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """Get the raw payload of one ingestion run.

    取得指定匯入執行的原始資料。
    """
    stmt = select(RawMarketPayload).where(RawMarketPayload.run_id == run_id)
    row = (await db.execute(stmt)).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Raw payload not found")
    return RawPayloadResponse.model_validate(row)


@router.get(
    "/corrections", response_model=CorrectionListResponse, summary="List corrections / 列出修正紀錄"
)
async def list_corrections_endpoint(
    table_name: Optional[str] = Query(
        None, description="Filter by canonical table name.\n\n依 canonical 資料表名稱篩選。"
    ),
    instrument_id: Optional[UUID] = Query(
        None, description="Filter by instrument UUID.\n\n依標的 UUID 篩選。"
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=1000),
    api_key: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    """List correction audit records, newest first; filterable by table or instrument.

    列出修正稽核紀錄，最新的在前；可依資料表或標的篩選。
    """
    rows, total = await list_corrections(db, table_name, instrument_id, page, page_size)
    total_pages = (total + page_size - 1) // page_size if total else 0

    return CorrectionListResponse(
        data=[
            CorrectionResponse(
                id=c.id,
                table_name=c.table_name,
                record_id=c.record_id,
                instrument_id=c.instrument_id,
                trade_date=c.trade_date,
                corrected_by=present_correction_actor(c.corrected_by),
                correction_reason=c.correction_reason,
                before_snapshot=c.before_snapshot,
                after_snapshot=c.after_snapshot,
                created_at=c.created_at,
            )
            for c in rows
        ],
        pagination=PaginationInfo(
            page=page,
            page_size=page_size,
            total_records=total,
            total_pages=total_pages,
        ),
    )


@router.post(
    "/runs/{run_id}/rerun",
    response_model=IngestResponse,
    status_code=202,
    summary="Rerun retained raw payload / 重新執行保留的原始 payload",
)
async def rerun_retained_raw(
    run_id: UUID,
    principal: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Create an audited normalization decision for retained raw, through FIFO.

    為保留中的原始資料建立經稽核的標準化決定，依 FIFO 排入。
    """
    try:
        new_run_id, run_status, _, _ = await IngestionService(
            db, admin_principal=principal
        ).rerun_from_raw(run_id)
    except RawPayloadNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return IngestResponse(
        success=True,
        run_id=new_run_id,
        status=run_status,
        message="Retained raw rerun durably queued",
    )


@router.post(
    "/runs/bulk-rerun",
    response_model=BulkRerunResponse,
    summary="Bulk rerun runs / 批次重新執行 run",
)
async def bulk_rerun_runs(
    dataset_key: Optional[str] = Query(
        None, description="Filter by dataset_key.\n\n依 dataset_key 篩選。"
    ),
    run_status: Optional[str] = Query(
        "completed",
        alias="status",
        description=(
            "Run status to include: completed / failed / all."
            "\n\n要包含的執行狀態：completed / failed / all。"
        ),
    ),
    limit: int = Query(
        100,
        ge=1,
        le=1000,
        description=(
            "Maximum runs queued per call, so one call cannot rerun all history unbounded."
            "\n\n單次最多排入的 run 數量，避免無界重跑全部歷史資料。"
        ),
    ),
    api_key: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    """Rerun normalization for existing runs that match the filters.

    Each matching run gets a new ingestion run, job, and outbox event.
    The summary is returned once every rerun is queued, without waiting for
    normalization to finish.

    針對符合篩選條件的既有執行紀錄重新執行標準化。

    每筆符合條件的紀錄會建立新的匯入執行、job 與 outbox event。
    全部排入後即回傳摘要，不等待標準化完成。
    """
    stmt = select(IngestionRun.run_id)
    if dataset_key:
        stmt = stmt.where(IngestionRun.dataset_key == dataset_key)
    if run_status and run_status != "all":
        stmt = stmt.where(IngestionRun.status == run_status)
    stmt = stmt.order_by(IngestionRun.created_at).limit(limit)

    result = await db.execute(stmt)
    run_ids = [row[0] for row in result.all()]

    service = IngestionService(db, admin_principal=api_key)
    queued = 0
    skipped = 0
    errors = 0
    new_run_ids: list[str] = []
    error_details: list[str] = []

    for run_id in run_ids:
        try:
            new_run_id, _, _, _ = await service.rerun_from_raw(run_id)
            new_run_ids.append(str(new_run_id))
            queued += 1
        except RawPayloadNotFoundError:
            await db.rollback()
            skipped += 1
        except Exception as e:
            await db.rollback()
            errors += 1
            error_details.append(f"{run_id}: {e}")

    return BulkRerunResponse(
        queued=queued,
        skipped=skipped,
        errors=errors,
        new_run_ids=new_run_ids,
        error_details=error_details,
    )


@router.post(
    "/instrument-cache/refresh",
    response_model=CacheTriggerResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Refresh instrument cache / 重新產生標的快取",
)
async def refresh_instrument_cache(
    background_tasks: BackgroundTasks,
    api_key: AdminPrincipal = Depends(require_operator),
):
    """Manually refresh the static instrument cache instruments.json.

    This long-running task is processed in the background.

    手動刷新靜態標的快取 instruments.json。

    這個長時間執行的任務會在背景處理。
    """

    def task_wrapper():
        print("Starting background cache generation...")
        exit_code = run_cache_generation()
        if exit_code == 0:
            print("Background cache generation completed successfully.")
        else:
            print("Background cache generation failed.")

    background_tasks.add_task(task_wrapper)

    return CacheTriggerResponse(
        message="Cache generation task has been queued in the background.", status="accepted"
    )


# ── Managed market/year calendars ───────────────────────────────────────────


@router.get(
    "/calendars/markets",
    response_model=list[CalendarMarketResponse],
    summary="List calendar markets / 列出交易日曆市場",
)
async def list_calendar_markets(
    _: AdminPrincipal = Depends(require_viewer), db: AsyncSession = Depends(get_db)
):
    from app.services.effective_calendar import MARKETS

    rows = {row.market: row for row in (await db.scalars(select(CalendarMarket))).all()}
    return [rows[market] for market in sorted(rows.keys() - MARKETS.keys())] + [
        rows.get(market)
        or CalendarMarketResponse(
            market=market,
            display_name=market,
            timezone=zone,
            weekend_days=[5, 6],
            default_session_open=opening,
            default_session_close=closing,
        )
        for market, (zone, opening, closing) in sorted(MARKETS.items())
    ]


@router.get("/calendars/effective", summary="Get effective calendar year / 取得生效的年度交易日曆")
async def get_effective_calendar_year(
    market: str = Query(..., min_length=1, max_length=10),
    year: int = Query(..., ge=1900, le=2200),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
) -> dict:
    from app.services.effective_calendar import effective_days

    try:
        return {"days": await effective_days(db, market, date(year, 1, 1), date(year, 12, 31))}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put(
    "/calendars/markets/{market}",
    response_model=CalendarMarketResponse,
    summary="Create or update calendar market / 建立或更新交易日曆市場",
)
async def upsert_calendar_market(
    market: str,
    body: CalendarMarketRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
):
    try:
        normalized = normalize_market(market)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if normalized != normalize_market(body.market):
        raise HTTPException(status_code=422, detail="market path and body must match")
    row = await db.get(CalendarMarket, normalized)
    if row is None:
        row = CalendarMarket(
            market=normalized,
            **body.model_dump(exclude={"market"}),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.add(row)
        action = "create_calendar_market"
    else:
        for field, value in body.model_dump(exclude={"market"}).items():
            setattr(row, field, value)
        row.updated_at = utc_now()
        action = "update_calendar_market"
    await record_admin_audit(
        db, principal, action=action, resource_type="calendar_market", resource_id=normalized
    )
    await db.refresh(row)
    return row


@router.get(
    "/calendars/years",
    response_model=list[CalendarRevisionResponse],
    summary="List calendar year revisions / 列出年度交易日曆修訂版",
)
async def list_calendar_years(
    market: str = Query(..., min_length=1, max_length=10),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    normalized = normalize_market(market)
    rows = (
        (
            await db.execute(
                select(CalendarYearRevision)
                .where(CalendarYearRevision.market == normalized)
                .order_by(CalendarYearRevision.year.desc(), CalendarYearRevision.revision.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_calendar_revision_response(row) for row in rows]


@router.get(
    "/calendars/days",
    response_model=CalendarYearResponse,
    summary="Get managed calendar year / 取得受管理的年度交易日曆",
)
async def get_managed_calendar_year(
    market: str = Query(..., min_length=1, max_length=10),
    year: int = Query(..., ge=1900, le=2200),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    row = await latest_revision(db, normalize_market(market), year)
    if row is None:
        raise HTTPException(status_code=404, detail="Managed calendar year not found")
    days = await revision_days(db, row.id)
    published = (
        await db.execute(
            select(CalendarYearRevision).where(
                CalendarYearRevision.market == row.market,
                CalendarYearRevision.year == row.year,
                CalendarYearRevision.status == "published",
            )
        )
    ).scalar_one_or_none()
    return CalendarYearResponse(
        revision=_calendar_revision_response(row),
        days=[
            CalendarManagedDayResponse(
                market=row.market,
                trade_date=day.trade_date,
                status=day.day_status,
                is_open=day.is_open,
                session_open=day.session_open,
                session_close=day.session_close,
                holiday_name=day.holiday_name,
                description=day.description,
                revision=row.revision,
                source_kind=day.source_kind,
            )
            for day in days
        ],
        published_revision=_calendar_revision_response(published) if published else None,
    )


@router.get(
    "/calendars/imports",
    response_model=list[CalendarImportResponse],
    summary="List calendar imports / 列出交易日曆匯入紀錄",
)
async def list_calendar_imports(
    market: str = Query(..., min_length=1, max_length=10),
    year: int = Query(..., ge=1900, le=2200),
    _: AdminPrincipal = Depends(require_viewer),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        (
            await db.execute(
                select(CalendarImportBatch)
                .where(
                    CalendarImportBatch.market == normalize_market(market),
                    CalendarImportBatch.year == year,
                )
                .order_by(CalendarImportBatch.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        CalendarImportResponse.model_validate(row).model_copy(
            update={"revision": row.base_revision + 1 if row.status == "applied" else None}
        )
        for row in rows
    ]


def _preview_response(batch: CalendarImportBatch) -> CalendarPreviewResponse:
    return CalendarPreviewResponse(
        batch_id=batch.id,
        market=batch.market,
        year=batch.year,
        input_format=batch.input_format,
        detected_encoding=batch.detected_encoding,
        base_revision=batch.base_revision,
        summary=batch.summary,
        warnings=batch.warnings,
        errors=batch.errors,
        days=[
            CalendarDayInput(
                trade_date=row["trade_date"],
                status=row["status"],
                holiday_name=row.get("holiday_name"),
                description=row.get("description"),
                session_open=row.get("session_open"),
                session_close=row.get("session_close"),
            )
            for row in batch.candidate_rows
        ],
        expires_at=batch.expires_at,
    )


@router.post(
    "/calendars/imports/json/preview",
    response_model=CalendarPreviewResponse,
    summary="Preview calendar JSON import / 預覽交易日曆 JSON 匯入",
)
async def preview_calendar_json(
    body: CalendarJsonPreviewRequest,
    principal: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    from app.services.effective_calendar import ensure_market_for_edit

    try:
        market = await ensure_market_for_edit(db, normalize_market(body.market))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if market is None or not market.active:
        raise HTTPException(status_code=404, detail="Active calendar market not found")
    try:
        rows = _apply_rows(
            year=body.year,
            market=market,
            rows=[item.model_dump(mode="json") for item in body.days],
            coverage_mode=body.coverage_mode,
        )
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    batch = await create_preview(
        db,
        market=market,
        year=body.year,
        input_format="json",
        rows=rows,
        source_bytes=None,
        source_filename=body.source_filename,
        detected_encoding=None,
        created_by=principal.actor_id,
        commit=False,
    )
    await record_admin_audit(
        db,
        principal,
        action="preview_calendar_json",
        resource_type="calendar_import",
        resource_id=str(batch.id),
        details={
            "market": batch.market,
            "year": batch.year,
            "base_revision": batch.base_revision,
            "actual_days": batch.summary.get("total"),
        },
    )
    return _preview_response(batch)


@router.post(
    "/calendars/imports/preview",
    response_model=CalendarPreviewResponse,
    summary="Preview TWSE calendar CSV import / 預覽 TWSE 交易日曆 CSV 匯入",
)
async def preview_twse_calendar_csv(
    body: CalendarCsvPreviewRequest,
    principal: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    from app.services.effective_calendar import ensure_market_for_edit

    try:
        market = await ensure_market_for_edit(db, normalize_market(body.market))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if market is None or not market.active:
        raise HTTPException(status_code=404, detail="Active calendar market not found")
    try:
        raw = b64decode(body.content_base64, validate=True)
        rows, encoding = parse_twse_csv(raw, year=body.year, market=market)
    except (ValueError, CalendarError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    batch = await create_preview(
        db,
        market=market,
        year=body.year,
        input_format="twse_csv",
        rows=rows,
        source_bytes=raw,
        source_filename=body.filename,
        detected_encoding=encoding,
        created_by=principal.actor_id,
        commit=False,
    )
    await record_admin_audit(
        db,
        principal,
        action="preview_calendar_csv",
        resource_type="calendar_import",
        resource_id=str(batch.id),
        details={
            "market": batch.market,
            "year": batch.year,
            "base_revision": batch.base_revision,
            "actual_days": batch.summary.get("total"),
            "source_sha256": batch.source_sha256,
        },
    )
    return _preview_response(batch)


@router.post(
    "/calendars/imports/{batch_id}/apply",
    response_model=CalendarRevisionResponse,
    summary="Apply calendar import preview / 套用交易日曆匯入預覽",
)
async def apply_calendar_preview(
    batch_id: UUID,
    body: CalendarApplyRequest,
    principal: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    try:
        revision = await apply_preview(
            db,
            batch_id=batch_id,
            expected_revision=body.expected_revision,
            actor=principal.actor_id,
            commit=False,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_admin_audit(
        db,
        principal,
        action="apply_calendar_preview",
        resource_type="calendar_year",
        resource_id=f"{revision.market}:{revision.year}",
        details={
            "revision": revision.revision,
            "batch_id": str(batch_id),
            "actual_days": revision.actual_days,
        },
    )
    return _calendar_revision_response(revision)


@router.patch(
    "/calendars/{market}/{trade_date}",
    response_model=CalendarRevisionResponse,
    summary="Edit calendar day / 編輯交易日曆單日",
)
async def edit_calendar_day(
    market: str,
    trade_date: date,
    body: CalendarMutationRequest,
    principal: AdminPrincipal = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
):
    normalized = normalize_market(market)
    from app.services.effective_calendar import ensure_market_for_edit

    try:
        await ensure_market_for_edit(db, normalized)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        revision = await clone_with_day_change(
            db,
            market=normalized,
            trade_date=trade_date,
            expected_revision=body.expected_revision,
            replacement=body.model_dump(exclude={"expected_revision", "reason"}, mode="json"),
            commit=False,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_admin_audit(
        db,
        principal,
        action="edit_calendar_day",
        resource_type="calendar_day",
        resource_id=f"{normalized}:{trade_date.isoformat()}",
        details={"revision": revision.revision, "reason": body.reason},
    )
    return _calendar_revision_response(revision)


@router.post(
    "/calendars/{market}/{year}/publish",
    response_model=CalendarRevisionResponse,
    summary="Publish calendar year / 發布年度交易日曆",
)
async def publish_calendar_year(
    market: str,
    year: int,
    body: CalendarPublishRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
):
    try:
        revision = await publish_revision(
            db,
            market=normalize_market(market),
            year=year,
            expected_revision=body.expected_revision,
            published_by=principal.actor_id,
            commit=False,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_admin_audit(
        db,
        principal,
        action="publish_calendar_year",
        resource_type="calendar_year",
        resource_id=f"{revision.market}:{year}",
        details={"revision": revision.revision},
    )
    return _calendar_revision_response(revision)


@router.post(
    "/calendars/{market}/{year}/rollback",
    response_model=CalendarRevisionResponse,
    summary="Roll back calendar year / 回復年度交易日曆",
)
async def rollback_calendar_year(
    market: str,
    year: int,
    body: CalendarRollbackRequest,
    principal: AdminPrincipal = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
):
    """Publish a new highest revision cloned from a prior complete revision.

    從先前一個完整的修訂版複製出新的最高修訂版並發布。
    """
    try:
        revision = await rollback_revision(
            db,
            market=normalize_market(market),
            year=year,
            target_revision=body.target_revision,
            expected_revision=body.expected_revision,
            published_by=principal.actor_id,
            commit=False,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CalendarError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_admin_audit(
        db,
        principal,
        action="rollback_calendar_year",
        resource_type="calendar_year",
        resource_id=f"{revision.market}:{year}",
        details={
            "revision": revision.revision,
            "target_revision": body.target_revision,
            "expected_revision": body.expected_revision,
        },
    )
    return _calendar_revision_response(revision)
