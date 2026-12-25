"""Thin HTTP routes for canonical read-only Serve queries.

Each route publishes a stable ``operation_id`` and descriptions written in
English first, then Traditional Chinese (see ``app/openapi_text.py``): clients
generate LLM tool definitions from this OpenAPI document, so the operation id
becomes the tool name and the descriptions become what the agent reads. The
English wording is what agents depend on; change it only on purpose.
"""

from collections.abc import AsyncIterator
from datetime import date, time
from typing import Annotated, Any, Literal, NamedTuple, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    require_intraday_serve_api_key,
    require_serve_api_key,
    verify_paginated_serve_api_key,
    verify_serve_api_key,
)
from app.dependencies import get_db
from app.schemas.serve import (
    BiasRatioListResponse,
    CalendarListResponse,
    CalendarResponse,
    CorporateActionListResponse,
    CorporateActionSubtypeValue,
    CorporateActionTypeValue,
    DatasetListResponse,
    EODLatestResponse,
    EODListResponse,
    ExchangeQuoteListResponse,
    FlowRankingInvestor,
    FlowRankingSide,
    FuturesContractListResponse,
    FuturesEODListResponse,
    HsicsClassificationListResponse,
    IndexChangeListResponse,
    IndexConstituentListResponse,
    IndexListResponse,
    InstitutionalFlowListResponse,
    InstitutionalFlowRankingResponse,
    InstitutionalFlowSummaryListResponse,
    InstrumentDetailResponse,
    InstrumentListResponse,
    InstrumentResolveResponse,
    InstrumentSort,
    IntradayBarListResponse,
    IntradayDownloadManifestResponse,
    IntradayInterval,
    IntradayTickListResponse,
    MarketFreshnessSummaryListResponse,
    MarketFreshnessSummaryResponse,
    MinuteListResponse,
    PanelRowListResponse,
    PanelTableListResponse,
    PublishedCalendarYearEnvelope,
    PublishedCalendarYearResponse,
    ServeErrorResponse,
    SortDirection,
)
from app.services import serve as serve_queries
from app.services import (
    serve_corporate_actions,
    serve_downloads,
    serve_flows,
    serve_indexes,
    serve_intraday,
    serve_panels,
)
from app.services.effective_calendar import published_calendar_year
from app.services.index_quality import CLOSE_ONLY_INDICES
from app.services.market_freshness import list_market_freshness
from app.services.serve_downloads import DOWNLOAD_SCOPE
from app.services.serve_errors import serve_error
from app.services.slot_identity import CanonicalSlotId

router = APIRouter()

ResponseMap = dict[int | str, dict[str, Any]]


class Text(NamedTuple):
    """One sentence of OpenAPI text, in English and in Traditional Chinese."""

    en: str
    zh: str


def _bilingual(*parts: Text) -> str:
    """Every English sentence, a blank line, then every Chinese sentence."""
    return " ".join(part.en for part in parts) + "\n\n" + "".join(part.zh for part in parts)


def _errors(
    extra: dict[int, Text | list[Text]] | None = None,
    *,
    paginated: bool = False,
    key_required: bool = False,
) -> ResponseMap:
    """Document the coded errors a route can return; every body is ``ServeErrorResponse``."""
    descriptions: dict[int, list[Text]] = {
        401: [
            Text(
                "`API_KEY_REQUIRED`: send a Serve API key in the `X-API-Key` header"
                + ("." if key_required else " (required when the deployment enforces Serve auth).")
                + " `API_KEY_INVALID`: the key is unknown, revoked, expired or not a Serve key.",
                "`API_KEY_REQUIRED`：請在 `X-API-Key` header 送出 Serve API key"
                + ("。" if key_required else "（部署啟用 Serve 認證時必填）。")
                + "`API_KEY_INVALID`：此 key 不存在、已撤銷、已過期，或不是 Serve key。",
            )
        ],
        403: [
            Text(
                "`SCOPE_REQUIRED`: the key lacks the scope named in `details.scope`.",
                "`SCOPE_REQUIRED`：此 key 缺少 `details.scope` 所列的 scope。",
            )
        ],
        422: [
            Text(
                "`INVALID_PARAMETER`: a parameter is malformed or out of range; `details.errors` "
                "lists each one.",
                "`INVALID_PARAMETER`：參數格式錯誤或超出範圍；`details.errors` 逐一列出。",
            )
        ],
        429: [
            Text(
                "`RATE_LIMITED`: the key's request allowance is used up; wait the number of "
                "seconds in the `Retry-After` header (also `details.retry_after_seconds`), "
                "then retry.",
                "`RATE_LIMITED`：此 key 的請求額度已用完；依 `Retry-After` header 指定的秒數"
                "（同 `details.retry_after_seconds`）等待後重試。",
            )
        ],
    }
    if paginated:
        descriptions[400] = [
            Text(
                "`PAGE_SIZE_EXCEEDS_KEY_LIMIT`: `page_size` is above the key's limit "
                "(`details.limit`); retry with a smaller `page_size`.",
                "`PAGE_SIZE_EXCEEDS_KEY_LIMIT`：`page_size` 超過此 key 的上限"
                "（`details.limit`）；請改用較小的 `page_size` 重試。",
            )
        ]
    for status, description in (extra or {}).items():
        descriptions.setdefault(status, []).extend(
            [description] if isinstance(description, Text) else description
        )
    return {
        status: {"model": ServeErrorResponse, "description": _bilingual(*texts)}
        for status, texts in sorted(descriptions.items())
    }


INSTRUMENT_NOT_FOUND = Text(
    "`INSTRUMENT_NOT_FOUND`: no instrument has this id.",
    "`INSTRUMENT_NOT_FOUND`：沒有此 id 的標的。",
)
UNKNOWN_INPUTS = Text(
    "`details.inputs` lists the unknown values.",
    "`details.inputs` 列出找不到的值。",
)
DATASET_NOT_AVAILABLE = Text(
    "`DATASET_NOT_AVAILABLE`: the instrument or market exists but has no data of this kind.",
    "`DATASET_NOT_AVAILABLE`：標的或市場存在，但沒有這類資料。",
)
INVALID_DATE_RANGE = Text(
    "`INVALID_DATE_RANGE`: dates are reversed or the range is too long.",
    "`INVALID_DATE_RANGE`：日期前後顛倒，或範圍過長。",
)
INVALID_CURSOR = Text(
    "`INVALID_CURSOR`: the cursor is malformed or was issued for other parameters.",
    "`INVALID_CURSOR`：游標格式錯誤，或是為其他參數發出的。",
)
INTRADAY_UNAVAILABLE = Text(
    "`INTRADAY_READS_BUSY`, `INTRADAY_DATA_CHANGING` or `INTRADAY_STORAGE_UNAVAILABLE`: "
    "temporary; retry later (honour `Retry-After` when present).",
    "`INTRADAY_READS_BUSY`、`INTRADAY_DATA_CHANGING` 或 `INTRADAY_STORAGE_UNAVAILABLE`："
    "暫時性錯誤；請稍後重試（有 `Retry-After` 時依其等待）。",
)
PANEL_UNAVAILABLE = Text(
    "`PANEL_READS_BUSY`, `PANEL_DATA_CHANGING` or `PANEL_STORAGE_UNAVAILABLE`: temporary; "
    "retry later (honour `Retry-After` when present).",
    "`PANEL_READS_BUSY`、`PANEL_DATA_CHANGING` 或 `PANEL_STORAGE_UNAVAILABLE`：暫時性錯誤；"
    "請稍後重試（有 `Retry-After` 時依其等待）。",
)
PANEL_TABLE_NOT_FOUND = Text(
    "`PANEL_TABLE_NOT_FOUND`: no panel table has this name; see `list_panel_tables`.",
    "`PANEL_TABLE_NOT_FOUND`：沒有這個名稱的面板表；見 `list_panel_tables`。",
)
CONFIGURATION_INVALID = Text(
    "`SERVE_CONFIGURATION_INVALID`: the dataset catalog is misconfigured; retry later.",
    "`SERVE_CONFIGURATION_INVALID`：資料集目錄設定有誤；請稍後重試。",
)
LOOKUP_ERRORS = [
    CONFIGURATION_INVALID,
    Text(
        "`LOOKUP_TIMEOUT`: the database cancelled a long lookup. Retry later.",
        "`LOOKUP_TIMEOUT`：資料庫已取消耗時過長的查詢，請稍後重試。",
    ),
]


async def _lookup_db(db: AsyncSession = Depends(get_db)) -> AsyncIterator[AsyncSession]:
    """Bound each read in PostgreSQL even if the HTTP client goes away."""
    try:
        # Transaction-local only. Keep any shorter timeout imposed by the database.
        await db.execute(
            text("""
            SELECT set_config('statement_timeout', '2000', true)
            WHERE current_setting('statement_timeout')::interval = interval '0'
               OR current_setting('statement_timeout')::interval > interval '2 seconds'
        """)
        )
        yield db
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "57014":
            raise
        raise serve_error(503, "LOOKUP_TIMEOUT", "Lookup cancelled. Retry later.") from exc


CALENDAR_MARKETS = Text("`TW`, `US`, `HK`, `CN` or `TAIFEX`", "`TW`、`US`、`HK`、`CN` 或 `TAIFEX`")
CALENDAR_MARKET_DESCRIPTION = (
    f"Calendar market: {CALENDAR_MARKETS.en}.\n\n日曆市場：{CALENDAR_MARKETS.zh}。"
)
PRODUCT_CODE_DESCRIPTION = (
    "TAIFEX product, case-insensitive: `TX`, `MTX`, `TMF`, `TE` or `TF`."
    "\n\n期交所商品，不分大小寫：`TX`、`MTX`、`TMF`、`TE` 或 `TF`。"
)

InstrumentIdQuery = Annotated[
    UUID,
    Query(
        description=(
            "FinDB instrument UUID. Find it with `list_instruments` (search by symbol or name)."
            "\n\nFinDB 標的 UUID。可用 `list_instruments`（以代號或名稱搜尋）查得。"
        ),
        examples=["0190a5c8-3f1e-7c2a-9b4d-5e6f7a8b9c0d"],
    ),
]
StartDateQuery = Annotated[
    date | None,
    Query(
        description=(
            "First exchange-local trade date to include (YYYY-MM-DD)."
            "\n\n要包含的第一個交易所當地交易日（YYYY-MM-DD）。"
        ),
        examples=["2026-11-02"],
    ),
]
EndDateQuery = Annotated[
    date | None,
    Query(
        description=(
            "Last exchange-local trade date to include (YYYY-MM-DD)."
            "\n\n要包含的最後一個交易所當地交易日（YYYY-MM-DD）。"
        ),
        examples=["2026-11-20"],
    ),
]
CursorQuery = Annotated[
    str | None,
    Query(
        description=(
            "Opaque `pagination.next_cursor` from the previous page. Omit for the first page; "
            "keep every other parameter unchanged while paging."
            "\n\n上一頁回傳的不透明 `pagination.next_cursor`。第一頁省略；翻頁時其他參數保持不變。"
        )
    ),
]


PAGE_DESCRIPTION = "Page number, starting at 1.\n\n頁碼，從 1 開始。"


def _page_size(default: int, maximum: int) -> Any:
    return Query(
        ge=1,
        le=maximum,
        description=(
            f"Rows per page, 1-{maximum} (default {default}). The API key may set a lower limit."
            f"\n\n每頁筆數，1-{maximum}（預設 {default}）。API key 可能設定更低的上限。"
        ),
    )


@router.get(
    "/datasets",
    response_model=DatasetListResponse,
    operation_id="list_datasets",
    summary="List the datasets FinDB serves / 列出 FinDB 提供的資料集",
    description=(
        "Returns every active dataset with its market, asset class, frequency, the endpoint "
        "that serves it (`data_kind`) and the stored date range. Call this first to learn "
        "which markets and data types exist. The legacy minute bars (`list_minute_bars`) "
        "are history only and not listed."
        "\n\n回傳每個啟用中的資料集，含市場、資產類別、頻率、提供它的端點（`data_kind`）"
        "與已儲存的日期範圍。請先呼叫此端點，了解有哪些市場與資料類型。舊版分 K"
        "（`list_minute_bars`）僅為歷史資料，不列在此處。"
    ),
    responses=_errors({503: LOOKUP_ERRORS}),
)
async def get_datasets(
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(_lookup_db),
) -> DatasetListResponse:
    return await serve_queries.list_datasets(db)


@router.get(
    "/instruments",
    response_model=InstrumentListResponse,
    operation_id="list_instruments",
    summary="Search instruments / 搜尋標的",
    description=(
        "Searches the instruments FinDB holds data for. `q` matches part of the symbol, name "
        "or instrument id; results are ranked so an exact symbol comes first. When you already "
        "know the market and symbol, use `resolve_instruments` instead. Each result's "
        "`coverage` shows the stored date range per endpoint. Uses page-number pagination with "
        "totals."
        "\n\n搜尋 FinDB 有資料的標的。`q` 比對代號、名稱或標的 id 的一部分；結果排序讓完全相符的"
        "代號排在最前。已知市場與代號時，改用 `resolve_instruments`。每筆結果的 `coverage` "
        "顯示各端點已儲存的日期範圍。使用頁碼分頁，並回傳總數。"
    ),
    responses=_errors({503: LOOKUP_ERRORS}, paginated=True),
)
async def get_instruments(
    q: Annotated[
        str | None,
        Query(
            max_length=200,
            description=(
                "Text to find in the symbol or name (case-insensitive), or a whole "
                "`instrument_id`. Results rank exact symbol, symbol prefix, name prefix, "
                "symbol substring, then name substring, unless `sort_by` is given."
                "\n\n要在代號或名稱中尋找的文字（不分大小寫），或完整的 `instrument_id`。"
                "除非指定 `sort_by`，結果依完全相符代號、代號前綴、名稱前綴、代號子字串、"
                "名稱子字串排序。"
            ),
            examples=["2330", "Apple"],
        ),
    ] = None,
    market: Annotated[
        str | None,
        Query(
            description="Only this market, e.g. `TW`, `US`, `HK`.\n\n只列此市場，例如 `TW`、`US`、`HK`。",
            examples=["TW"],
        ),
    ] = None,
    asset_class: Annotated[
        str | None,
        Query(
            description=(
                "Only this asset class, e.g. `equity`, `etf`, `index`, `future`."
                "\n\n只列此資產類別，例如 `equity`、`etf`、`index`、`future`。"
            ),
            examples=["equity"],
        ),
    ] = None,
    status_filter: Annotated[
        str | None,
        Query(
            alias="status",
            description="Only this listing status, e.g. `active`.\n\n只列此上市狀態，例如 `active`。",
        ),
    ] = None,
    has_eod: Annotated[
        bool | None,
        Query(
            description=(
                "true: only instruments with daily bars; false: only those without."
                "\n\ntrue：只列有日 K 的標的；false：只列沒有的。"
            )
        ),
    ] = None,
    has_minute: Annotated[
        bool | None,
        Query(
            description=(
                "true: only instruments with legacy minute bars; false: without."
                "\n\ntrue：只列有舊版分 K 的標的；false：只列沒有的。"
            )
        ),
    ] = None,
    sort_by: Annotated[
        InstrumentSort | None,
        Query(
            description=(
                "Sort field. Default: `relevance` when `q` is given (exact symbol, symbol "
                "prefix, name prefix, symbol substring, then the rest; shorter symbols first), "
                "otherwise `market`."
                "\n\n排序欄位。預設：有 `q` 時為 `relevance`（完全相符代號、代號前綴、名稱前綴、"
                "代號子字串，再來是其餘；較短的代號在前），否則為 `market`。"
            )
        ),
    ] = None,
    sort_dir: Annotated[SortDirection, Query(description="Sort direction.\n\n排序方向。")] = "asc",
    page: Annotated[int, Query(ge=1, description=PAGE_DESCRIPTION)] = 1,
    page_size: Annotated[int, _page_size(50, 1000)] = 50,
    _: str | None = Depends(verify_paginated_serve_api_key(50)),
    db: AsyncSession = Depends(_lookup_db),
) -> InstrumentListResponse:
    return await serve_queries.list_instruments(
        db,
        q=q,
        market=market,
        asset_class=asset_class,
        status=status_filter,
        has_eod=has_eod,
        has_minute=has_minute,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/instruments/resolve",
    response_model=InstrumentResolveResponse,
    operation_id="resolve_instruments",
    summary="Find instruments by exact market and symbol / 以市場與代號精確查找標的",
    description=(
        "Turns up to 50 `MARKET:SYMBOL` values (e.g. `TW:2330,US:AAPL,HK:700`) into FinDB "
        "instruments in one call, with each one's `instrument_id` and stored date ranges. "
        "Matching is exact after normalization: case-insensitive, and HK numeric codes are "
        "zero-padded to five digits. Each input gets its own `status`, so unknown symbols do "
        "not fail the request. Use this before the data endpoints whenever the symbol is known."
        "\n\n一次將最多 50 個 `MARKET:SYMBOL` 值（例如 `TW:2330,US:AAPL,HK:700`）轉成 FinDB "
        "標的，附上各自的 `instrument_id` 與已儲存的日期範圍。正規化後精確比對：不分大小寫，"
        "港股數字代號補零至五位。每個輸入有自己的 `status`，找不到的代號不會讓整個請求失敗。"
        "已知代號時，呼叫資料端點前先用此端點。"
    ),
    responses=_errors(
        {
            422: Text(
                "`INVALID_SYMBOLS`: `symbols` is empty, has more than 50 values, or a value "
                "lacks a market.",
                "`INVALID_SYMBOLS`：`symbols` 為空、超過 50 個值，或有值缺少市場。",
            ),
            503: CONFIGURATION_INVALID,
        }
    ),
)
async def resolve_instruments(
    symbols: Annotated[
        str,
        Query(
            description=(
                "Comma-separated `MARKET:SYMBOL` values, at most 50. A value without `MARKET:` "
                "uses `market`."
                "\n\n以逗號分隔的 `MARKET:SYMBOL` 值，最多 50 個。沒有 `MARKET:` 的值使用 `market`。"
            ),
            examples=["TW:2330,US:AAPL,HK:700"],
        ),
    ],
    market: Annotated[
        str | None,
        Query(
            description=(
                "Market for values given without `MARKET:`, e.g. `TW`."
                "\n\n沒有 `MARKET:` 的值所用的市場，例如 `TW`。"
            )
        ),
    ] = None,
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(get_db),
) -> InstrumentResolveResponse:
    return await serve_queries.resolve_instruments(db, symbols_raw=symbols, market=market)


@router.get(
    "/instruments/{instrument_id}",
    response_model=InstrumentDetailResponse,
    operation_id="get_instrument",
    summary="Get one instrument / 取得單一標的",
    description=(
        "Returns one instrument and the stored date range of each kind of data it has."
        "\n\n回傳一個標的，以及它每種資料已儲存的日期範圍。"
    ),
    responses=_errors({404: INSTRUMENT_NOT_FOUND, 503: CONFIGURATION_INVALID}),
)
async def get_instrument(
    instrument_id: Annotated[UUID, Path(description="FinDB instrument UUID.\n\nFinDB 標的 UUID。")],
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(get_db),
) -> InstrumentDetailResponse:
    return await serve_queries.get_instrument(db, instrument_id)


InstrumentsQuery = Annotated[
    str,
    Query(
        description=(
            "Comma-separated instruments, at most 50, each a FinDB UUID or `MARKET:SYMBOL` "
            "(markets may differ). Symbols are matched like `resolve_instruments`."
            "\n\n以逗號分隔的標的，最多 50 個，每個是 FinDB UUID 或 `MARKET:SYMBOL`"
            "（市場可不同）。代號比對方式同 `resolve_instruments`。"
        ),
        examples=["TW:2330,US:AAPL,HK:700"],
    ),
]
ORDER_DESCRIPTION = (
    "`desc` (default): newest trade date first; `asc`: oldest first."
    "\n\n`desc`（預設）：最新交易日在前；`asc`：最舊在前。"
)
SELECTOR_ERRORS = Text(
    "`AMBIGUOUS_INSTRUMENT`: a `MARKET:SYMBOL` matches several asset classes; "
    "`details.matches` lists the candidate ids to use instead. `INVALID_SYMBOLS`: a value is "
    "neither a UUID nor `MARKET:SYMBOL`, or there are more than 50.",
    "`AMBIGUOUS_INSTRUMENT`：某個 `MARKET:SYMBOL` 對應多個資產類別；`details.matches` "
    "列出可改用的候選 id。`INVALID_SYMBOLS`：有值既不是 UUID 也不是 `MARKET:SYMBOL`，"
    "或超過 50 個。",
)
CLOSE_ONLY_EN = ", ".join(f"`{market}:{symbol}`" for market, symbol in sorted(CLOSE_ONLY_INDICES))
CLOSE_ONLY_ZH = "、".join(f"`{market}:{symbol}`" for market, symbol in sorted(CLOSE_ONLY_INDICES))


@router.get(
    "/eod",
    response_model=EODListResponse,
    operation_id="list_eod",
    summary="Daily OHLCV bars / 日 K（OHLCV）",
    description=(
        "Daily bars for equities, ETFs and indices. Give exactly one scope: `instruments` (up "
        "to 50, may mix markets) or `market` for every instrument of one market. Rows are "
        "ordered by trade date (`order`), then instrument. Prices are as traded (not adjusted "
        "for splits or dividends); `units` gives the volume unit per asset class. Dates are "
        "exchange-local and inclusive; without dates every stored date is returned, so give a "
        "range and follow `pagination.next_cursor` until it is null. For just the latest bar, "
        "use `get_latest_eod`. For the indices "
        + CLOSE_ONLY_EN
        + " only `close` is reliable: their open, high and low are vendor fills (each row "
        "carries the DQ warning `INDEX_OHL_UNRELIABLE`)."
        "\n\n股票、ETF 與指數的日 K。只能指定一種範圍：`instruments`（最多 50 個，可混合市場）"
        "或 `market`（該市場的全部標的）。資料列依交易日（`order`）排序，再依標的排序。"
        "價格為成交價（未依分割或股利還原）；`units` 提供各資產類別的成交量單位。日期為交易所"
        "當地日期且包含頭尾；不給日期時會回傳所有已儲存日期，因此請給範圍，並依 "
        "`pagination.next_cursor` 翻頁直到它為 null。只需要最新一根時，用 `get_latest_eod`。"
        "指數 "
        + CLOSE_ONLY_ZH
        + " 只有 `close` 可靠：它們的開盤價、最高價與最低價是供應商填補的值（每列帶有 DQ "
        "警告 `INDEX_OHL_UNRELIABLE`）。"
    ),
    responses=_errors(
        {
            404: [INSTRUMENT_NOT_FOUND, UNKNOWN_INPUTS],
            422: [
                Text(
                    "`QUERY_SCOPE_REQUIRED`: give `instruments` or `market`, not both.",
                    "`QUERY_SCOPE_REQUIRED`：請給 `instruments` 或 `market`，不可同時給。",
                ),
                SELECTOR_ERRORS,
                DATASET_NOT_AVAILABLE,
                INVALID_DATE_RANGE,
                INVALID_CURSOR,
            ],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def get_eod(
    instruments: Annotated[
        str | None,
        Query(
            description=(
                "Comma-separated instruments, at most 50, each a FinDB UUID or `MARKET:SYMBOL`. "
                "Do not combine with `market`."
                "\n\n以逗號分隔的標的，最多 50 個，每個是 FinDB UUID 或 `MARKET:SYMBOL`。"
                "不可與 `market` 併用。"
            ),
            examples=["TW:2330,US:AAPL"],
        ),
    ] = None,
    market: Annotated[
        str | None,
        Query(
            description="Every instrument of this market, e.g. `TW`.\n\n此市場的全部標的，例如 `TW`。",
            examples=["TW"],
        ),
    ] = None,
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    order: Annotated[SortDirection, Query(description=ORDER_DESCRIPTION)] = "desc",
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> EODListResponse:
    return await serve_queries.list_eod(
        db,
        instruments_raw=instruments,
        market=market,
        start_date=start_date,
        end_date=end_date,
        order=order,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/eod/latest",
    response_model=EODLatestResponse,
    operation_id="get_latest_eod",
    summary="Latest daily close of several instruments / 多個標的的最新日收盤價",
    description=(
        "For up to 50 instruments (may mix markets), the latest stored daily bar on or before "
        "`as_of_date`, with the previous bar's close and the change in price and percent. "
        "The change is reported only when the previous bar is the prior session of the market "
        "calendar (`missing_sessions` is 0). "
        "Inputs that cannot be answered are listed in `missing` with a reason instead of "
        "failing the request. Check `trade_date`: a market's latest bar may be from an earlier "
        "day than today (see `list_market_freshness`)."
        "\n\n最多 50 個標的（可混合市場）在 `as_of_date` 當天或之前最新一根已儲存的日 K，"
        "附上前一根的收盤價，以及價格與百分比漲跌。只有前一根是市場交易日曆的上一個交易時段"
        "（`missing_sessions` 為 0）時才回報漲跌。無法回答的輸入會列在 `missing` 並附原因，"
        "而不是讓請求失敗。請檢查 `trade_date`：某市場最新一根可能早於今天"
        "（見 `list_market_freshness`）。"
    ),
    responses=_errors(
        {
            422: Text(
                "`INVALID_SYMBOLS`: a value is malformed or there are more than 50.",
                "`INVALID_SYMBOLS`：有值格式錯誤，或超過 50 個。",
            )
        }
    ),
)
async def get_latest_eod(
    instruments: InstrumentsQuery,
    as_of_date: Annotated[
        date | None,
        Query(
            description=(
                "Latest exchange-local trade date to consider (YYYY-MM-DD); default: the latest "
                "stored. On a holiday the bar before it is returned."
                "\n\n要考慮的最晚交易所當地交易日（YYYY-MM-DD）；預設：最新已儲存日期。"
                "遇到假日時回傳它之前的那一根。"
            ),
            examples=["2026-11-20"],
        ),
    ] = None,
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(get_db),
) -> EODLatestResponse:
    return await serve_queries.latest_eod(db, instruments_raw=instruments, as_of_date=as_of_date)


@router.get(
    "/eod/bias-ratios",
    response_model=BiasRatioListResponse,
    operation_id="list_bias_ratios",
    summary="Bias ratios of TW daily closes / 台股日收盤價乖離率",
    description=(
        "Bias ratio of TW stocks, ETFs and indices: the close's distance from its simple "
        "moving average, (close - sma) / sma * 100, for windows of 5, 10, 20, 60, 120 and 240 "
        "stored bars. Computed on each read from unadjusted closes; nothing is stored. A value "
        "is null with a `reason` when the window lacks history, skips open sessions of the "
        "market calendar, or has no close. Without dates each instrument's latest bar is "
        "answered (on or before `end_date` if given); with `start_date` every bar from it to "
        "`end_date` (at most 366 dates) is answered. Other markets return "
        "`DATASET_NOT_AVAILABLE`."
        "\n\n台股股票、ETF 與指數的乖離率：收盤價與其簡單移動平均的距離，"
        "(close - sma) / sma * 100，視窗為 5、10、20、60、120 與 240 根已儲存的 K 棒。"
        "每次讀取時以未還原收盤價計算，不儲存結果。視窗歷史不足、跳過市場交易日曆的開市交易"
        "時段，或缺少收盤價時，值為 null 並附 `reason`。不給日期時回答每個標的最新一根"
        "（有 `end_date` 時為當天或之前）；給 `start_date` 時回答從它到 `end_date` 的每一根"
        "（最多 366 個日期）。其他市場回傳 `DATASET_NOT_AVAILABLE`。"
    ),
    responses=_errors(
        {
            404: [INSTRUMENT_NOT_FOUND, UNKNOWN_INPUTS],
            422: [
                SELECTOR_ERRORS,
                DATASET_NOT_AVAILABLE,
                Text(
                    "`INVALID_WINDOWS`: a window is not one of 5, 10, 20, 60, 120, 240.",
                    "`INVALID_WINDOWS`：有視窗不是 5、10、20、60、120、240 之一。",
                ),
                INVALID_DATE_RANGE,
                INVALID_CURSOR,
            ],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def list_bias_ratios(
    instruments: Annotated[
        str,
        Query(
            description=(
                "Comma-separated TW instruments, at most 50, each a FinDB UUID or "
                "`MARKET:SYMBOL` (stocks, ETFs or indices such as `TW:^TWII`)."
                "\n\n以逗號分隔的台股標的，最多 50 個，每個是 FinDB UUID 或 `MARKET:SYMBOL`"
                "（股票、ETF，或如 `TW:^TWII` 的指數）。"
            ),
            examples=["TW:2330,TW:0050"],
        ),
    ],
    windows: Annotated[
        str | None,
        Query(
            description=(
                "Comma-separated windows from 5, 10, 20, 60, 120 and 240 bars; default: all six."
                "\n\n以逗號分隔的視窗，從 5、10、20、60、120 與 240 根中選；預設：全部六個。"
            ),
            examples=["5,20,60"],
        ),
    ] = None,
    start_date: Annotated[
        date | None,
        Query(
            description=(
                "First exchange-local trade date to answer (YYYY-MM-DD). Omit to answer only "
                "the latest bar."
                "\n\n要回答的第一個交易所當地交易日（YYYY-MM-DD）。省略時只回答最新一根。"
            ),
            examples=["2026-11-01"],
        ),
    ] = None,
    end_date: Annotated[
        date | None,
        Query(
            description=(
                "Last exchange-local trade date (YYYY-MM-DD), inclusive; default: the latest "
                "stored, or 365 days after `start_date`."
                "\n\n最後一個交易所當地交易日（YYYY-MM-DD），包含當天；預設：最新已儲存日期，"
                "或 `start_date` 之後 365 天。"
            ),
            examples=["2026-11-20"],
        ),
    ] = None,
    order: Annotated[SortDirection, Query(description=ORDER_DESCRIPTION)] = "desc",
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> BiasRatioListResponse:
    return await serve_queries.list_bias_ratios(
        db,
        instruments_raw=instruments,
        windows_raw=windows,
        start_date=start_date,
        end_date=end_date,
        order=order,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/minute",
    response_model=MinuteListResponse,
    operation_id="list_minute_bars",
    summary="Legacy one-minute bars (history only) / 舊版 1 分 K（僅歷史）",
    description=(
        "Historical TW one-minute bars from a retired provider; this dataset no longer "
        "updates and is not listed by `list_datasets`. For current intraday data use "
        "`list_intraday_bars`. One instrument per "
        "call, newest first. `start_date` and `end_date` go together and may span at most "
        "five years; without them the month before the latest stored date is returned (see "
        "`range`). Volume is in shares."
        "\n\n來自已退役供應商的台股歷史 1 分 K；此資料集不再更新，也不列在 `list_datasets`。"
        "目前的盤中資料請用 "
        "`list_intraday_bars`。每次呼叫一個標的，最新在前。`start_date` 與 `end_date` 須一起給，"
        "範圍最多五年；不給時回傳最新已儲存日期前一個月（見 `range`）。成交量單位為股。"
    ),
    responses=_errors(
        {
            404: INSTRUMENT_NOT_FOUND,
            422: [DATASET_NOT_AVAILABLE, INVALID_DATE_RANGE, INVALID_CURSOR],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def get_minute(
    instrument_id: InstrumentIdQuery,
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> MinuteListResponse:
    return await serve_queries.list_minute(
        db,
        instrument_id=instrument_id,
        start_date=start_date,
        end_date=end_date,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/intraday/bars",
    response_model=IntradayBarListResponse,
    operation_id="list_intraday_bars",
    summary="Intraday bars (1m to 60m) / 盤中 K 棒（1 分到 60 分）",
    description=(
        "Intraday bars of one TW equity or ETF, oldest first. `interval` aggregates the "
        "one-minute bars into 5m, 15m, 30m or 60m bars labelled by their end time; minutes "
        "without trades have no bar. `start_date` and `end_date` go together: at most 31 "
        "calendar days for `1m`, 366 for the others. Without them the latest stored trade date "
        "is returned (see `range`). Volume is in lots of 1,000 shares, not shares; see `units`. "
        "Always needs an API key; follow `pagination.next_cursor` until it is null."
        "\n\n單一台股股票或 ETF 的盤中 K 棒，最舊在前。`interval` 將 1 分 K 彙總成 5m、15m、"
        "30m 或 60m K 棒，以結束時間標示；沒有成交的分鐘沒有 K 棒。`start_date` 與 `end_date` "
        "須一起給：`1m` 最多 31 個日曆日，其他最多 366 個。不給時回傳最新已儲存交易日"
        "（見 `range`）。成交量單位為張（1,000 股），不是股；見 `units`。一律需要 API key；"
        "依 `pagination.next_cursor` 翻頁直到它為 null。"
    ),
    responses=_errors(
        {
            404: INSTRUMENT_NOT_FOUND,
            422: [DATASET_NOT_AVAILABLE, INVALID_DATE_RANGE, INVALID_CURSOR],
            503: INTRADAY_UNAVAILABLE,
        },
        paginated=True,
        key_required=True,
    ),
)
async def get_intraday_bars(
    instrument_id: InstrumentIdQuery,
    interval: Annotated[IntradayInterval, Query(description="Bar interval.\n\nK 棒週期。")] = "1m",
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(200, 1000)] = 200,
    _: str = Depends(require_intraday_serve_api_key(200, cost=lambda page_size: 1)),
    db: AsyncSession = Depends(get_db),
) -> IntradayBarListResponse:
    return await serve_intraday.list_intraday_bars(
        db,
        instrument_id=instrument_id,
        interval=interval,
        start_date=start_date,
        end_date=end_date,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/intraday/ticks",
    response_model=IntradayTickListResponse,
    operation_id="list_intraday_ticks",
    summary="Trade ticks of one day / 單日逐筆成交",
    description=(
        "Every trade of one TW equity or ETF on one trade date, in trade order. Without "
        "`trade_date` the latest stored date is used (`anchor`). `start_time` and `end_time` "
        "narrow the day by exchange-local time. Volume is in lots of 1,000 shares. Always "
        "needs an API key; each started 1,000 rows of `page_size` counts as one request "
        "against the rate limit."
        "\n\n單一台股股票或 ETF 在一個交易日的每筆成交，依成交順序。不給 `trade_date` 時使用"
        "最新已儲存日期（`anchor`）。`start_time` 與 `end_time` 以交易所當地時間縮小當天範圍。"
        "成交量單位為張（1,000 股）。一律需要 API key；`page_size` 每開始一個 1,000 筆，"
        "就計為速率限制的一次請求。"
    ),
    responses=_errors(
        {
            404: INSTRUMENT_NOT_FOUND,
            422: [DATASET_NOT_AVAILABLE, INVALID_CURSOR],
            503: INTRADAY_UNAVAILABLE,
        },
        paginated=True,
        key_required=True,
    ),
)
async def get_intraday_ticks(
    instrument_id: InstrumentIdQuery,
    trade_date: Annotated[
        date | None,
        Query(
            description=(
                "Exchange-local trade date (YYYY-MM-DD); default: latest stored."
                "\n\n交易所當地交易日（YYYY-MM-DD）；預設：最新已儲存日期。"
            )
        ),
    ] = None,
    start_time: Annotated[
        time | None,
        Query(
            description=(
                "Earliest exchange-local time to include, `HH:MM[:SS]`, no timezone."
                "\n\n要包含的最早交易所當地時間，`HH:MM[:SS]`，不含時區。"
            )
        ),
    ] = None,
    end_time: Annotated[
        time | None,
        Query(
            description=(
                "Latest exchange-local time to include, `HH:MM[:SS]`, no timezone."
                "\n\n要包含的最晚交易所當地時間，`HH:MM[:SS]`，不含時區。"
            )
        ),
    ] = None,
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(200, 5000)] = 200,
    # A tick page counts one unit per started thousand rows.
    _: str = Depends(
        require_intraday_serve_api_key(200, cost=lambda page_size: -(-page_size // 1000))
    ),
    db: AsyncSession = Depends(get_db),
) -> IntradayTickListResponse:
    return await serve_intraday.list_intraday_ticks(
        db,
        instrument_id=instrument_id,
        trade_date=trade_date,
        start_time=start_time,
        end_time=end_time,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/intraday/downloads",
    response_model=IntradayDownloadManifestResponse,
    operation_id="get_intraday_download_manifest",
    summary="Parquet download links for one instrument-month / 單一標的單月的 Parquet 下載連結",
    description=(
        "For bulk research: presigned URLs of the Parquet objects holding one instrument's "
        "intraday bars or ticks for one month, valid until `expires_at`. Read only the trade "
        "dates listed under each object. Needs a key with the `intraday_download` scope; each "
        "object counts against the key's daily quota. Not useful inside a conversation: use "
        "`list_intraday_bars` or `list_intraday_ticks` instead."
        "\n\n供大量研究使用：單一標的一個月盤中 K 棒或逐筆成交 Parquet 物件的預簽 URL，"
        "在 `expires_at` 前有效。只讀取各物件下列出的交易日。需要具 `intraday_download` scope "
        "的 key；每個物件計入該 key 的每日額度。不適合在對話中使用：請改用 "
        "`list_intraday_bars` 或 `list_intraday_ticks`。"
    ),
    responses=_errors(
        {
            404: INSTRUMENT_NOT_FOUND,
            422: DATASET_NOT_AVAILABLE,
            429: Text(
                "`DOWNLOAD_QUOTA_EXCEEDED`: today's object quota is used up; `Retry-After` is "
                "the seconds until the next UTC day.",
                "`DOWNLOAD_QUOTA_EXCEEDED`：今天的物件額度已用完；`Retry-After` 是距離下一個 "
                "UTC 日的秒數。",
            ),
            503: INTRADAY_UNAVAILABLE,
        },
        key_required=True,
    ),
)
async def get_intraday_download_manifest(
    instrument_id: InstrumentIdQuery,
    month: Annotated[
        str,
        Query(
            min_length=7,
            max_length=7,
            description="Month to download, `YYYY-MM`.\n\n要下載的月份，`YYYY-MM`。",
            examples=["2026-11"],
        ),
    ],
    kind: Annotated[
        Literal["bars", "ticks"],
        Query(
            description=(
                "`bars` for 1m bars, `ticks` for trades.\n\n`bars` 為 1 分 K，`ticks` 為逐筆成交。"
            )
        ),
    ] = "bars",
    key_id: str = Depends(
        require_intraday_serve_api_key(None, cost=lambda page_size: 1, scope=DOWNLOAD_SCOPE)
    ),
    db: AsyncSession = Depends(get_db),
) -> IntradayDownloadManifestResponse:
    return await serve_downloads.intraday_download_manifest(
        db, key_id=UUID(key_id), instrument_id=instrument_id, kind=kind, month=month
    )


@router.get(
    "/futures/eod",
    response_model=FuturesEODListResponse,
    operation_id="list_futures_eod",
    summary="TAIFEX futures daily quotes per contract / 期交所期貨各合約每日行情",
    description=(
        "Daily quotes of individual TAIFEX futures contracts (each expiry separately; no "
        "continuous series), with `regular` and `after_hours` sessions as separate rows. "
        "Rows are ordered by trade date (`order`). Missing prices, settlement or open interest are "
        "null; a 0 volume means no trades. Follow `pagination.next_cursor` until it is null."
        "\n\n期交所個別期貨合約的每日行情（各到期月分開；不提供連續月序列），`regular` 與 "
        "`after_hours` 交易時段分成不同列。資料列依交易日（`order`）排序。缺少的價格、結算價"
        "或未平倉量為 null；成交量 0 表示沒有成交。依 `pagination.next_cursor` 翻頁直到它為 "
        "null。"
    ),
    responses=_errors(
        {
            422: [
                Text(
                    "`INVALID_PRODUCT`, `INVALID_SESSION` or `INVALID_CONTRACT`: unsupported "
                    "value.",
                    "`INVALID_PRODUCT`、`INVALID_SESSION` 或 `INVALID_CONTRACT`：不支援的值。",
                ),
                DATASET_NOT_AVAILABLE,
                INVALID_DATE_RANGE,
                INVALID_CURSOR,
            ],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def get_futures_eod(
    product_code: Annotated[
        str | None,
        Query(
            description=PRODUCT_CODE_DESCRIPTION,
            examples=["TX"],
        ),
    ] = None,
    contract_code: Annotated[
        str | None,
        Query(
            description=(
                "One contract, `<product>:<contract_month>`."
                "\n\n單一合約，`<product>:<contract_month>`。"
            ),
            examples=["TX:202612"],
        ),
    ] = None,
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    session: Annotated[
        str | None,
        Query(
            description=(
                "Only `regular` or only `after_hours` rows."
                "\n\n只列 `regular` 或只列 `after_hours` 的資料列。"
            )
        ),
    ] = None,
    order: Annotated[SortDirection, Query(description=ORDER_DESCRIPTION)] = "desc",
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> FuturesEODListResponse:
    return await serve_queries.list_futures_eod(
        db,
        product_code=product_code,
        contract_code=contract_code,
        start_date=start_date,
        end_date=end_date,
        session=session,
        order=order,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/futures/contracts",
    response_model=FuturesContractListResponse,
    operation_id="list_futures_contracts",
    summary="TAIFEX futures contracts and their quoted dates / 期交所期貨合約與有行情的日期",
    description=(
        "Lists TAIFEX expiry contracts with the first and latest trade date FinDB holds quotes "
        "for, most recently quoted first. Use `active_on` to find the contracts that traded on "
        "a date (e.g. today's near-month contract), then pass `contract_code` to "
        "`list_futures_eod`. FinDB records neither expiry nor final settlement dates; the latest "
        "trade date is only the last day FinDB holds a quote for."
        "\n\n列出期交所各到期月合約，以及 FinDB 持有行情的第一個與最新交易日，最近有行情者在前。"
        "用 `active_on` 找出某日有交易的合約（例如今天的近月合約），再把 `contract_code` 傳給 "
        "`list_futures_eod`。FinDB 不記錄到期日，也不記錄最後結算日；最新交易日只是 FinDB 最後一天"
        "持有行情的日期。"
    ),
    responses=_errors(
        {
            422: [
                Text(
                    "`INVALID_PRODUCT`: unsupported product code.",
                    "`INVALID_PRODUCT`：不支援的商品代碼。",
                ),
                DATASET_NOT_AVAILABLE,
                INVALID_CURSOR,
            ],
            503: LOOKUP_ERRORS,
        },
        paginated=True,
    ),
)
async def get_futures_contracts(
    product_code: Annotated[
        str | None,
        Query(
            description=PRODUCT_CODE_DESCRIPTION,
            examples=["TX"],
        ),
    ] = None,
    active_on: Annotated[
        date | None,
        Query(
            description=(
                "Only contracts quoted on or around this TAIFEX trade date: first quoted on or "
                "before it and last quoted on or after it."
                "\n\n只列在此期交所交易日前後有行情的合約：第一次有行情在當天或之前，"
                "且最後一次有行情在當天或之後。"
            ),
            examples=["2026-11-20"],
        ),
    ] = None,
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(_lookup_db),
) -> FuturesContractListResponse:
    return await serve_queries.list_futures_contracts(
        db, product_code=product_code, active_on=active_on, cursor=cursor, page_size=page_size
    )


@router.get(
    "/exchange-quotes",
    response_model=ExchangeQuoteListResponse,
    operation_id="list_exchange_quotes",
    summary="Exchange official daily quotation report rows (HKEX) / 交易所官方每日行情報表（港交所）",
    description=(
        "Rows of the exchange's official daily quotation report for up to 50 instruments: "
        "previous close, official close, high, low, closing bid and ask, board and whether "
        "the security traded. Currently HK equities from HKEX. `list_eod` already carries the "
        "official close, high, low and volume for these instruments; use this for the "
        "previous close, bid/ask or trading status. Suspended securities have no row."
        "\n\n最多 50 個標的在交易所官方每日行情報表中的資料列：前收盤價、官方收盤價、最高價、"
        "最低價、收盤買價與賣價、板別，以及該證券是否有成交。目前為港交所的港股。`list_eod` "
        "已提供這些標的的官方收盤價、最高價、最低價與成交量；需要前收盤價、買賣價或交易狀態時"
        "才用此端點。停牌證券沒有資料列。"
    ),
    responses=_errors(
        {
            404: [INSTRUMENT_NOT_FOUND, UNKNOWN_INPUTS],
            422: [SELECTOR_ERRORS, DATASET_NOT_AVAILABLE, INVALID_DATE_RANGE, INVALID_CURSOR],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def get_exchange_quotes(
    instruments: InstrumentsQuery,
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    order: Annotated[SortDirection, Query(description=ORDER_DESCRIPTION)] = "desc",
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> ExchangeQuoteListResponse:
    return await serve_queries.list_exchange_quotes(
        db,
        instruments_raw=instruments,
        start_date=start_date,
        end_date=end_date,
        order=order,
        cursor=cursor,
        page_size=page_size,
    )


BoardQuery = Annotated[
    Literal["TWSE", "TPEX"] | None,
    Query(
        description=(
            "Only this board: `TWSE` (listed market) or `TPEX` (over-the-counter market). "
            "Default: every active board."
            "\n\n只列此板別：`TWSE`（上市）或 `TPEX`（上櫃）。預設：全部啟用中的板別。"
        )
    ),
]
INTERNAL_USE = Text(
    "For internal use only, as the exchanges publish it.",
    "僅供內部使用，內容依交易所公布。",
)


@router.get(
    "/institutional-flows",
    response_model=InstitutionalFlowListResponse,
    operation_id="list_institutional_flows",
    summary="Three institutional investors flows by security (TW, shares) / 個股三大法人買賣超（台股，股數）",
    description=(
        "Daily buy, sell and net shares of the three major institutional investors ("
        "foreign investors, investment trusts and securities dealers) per security, as TWSE "
        "and TPEx publish them, warrants included. Give one scope: `instruments` (up to 50 TW "
        "stocks or ETFs) or `symbols` (up to 50 listed codes, e.g. warrants) over "
        "`start_date`..`end_date`; or only `trade_date` for that day's whole table, which may "
        "be sorted by a net flow (`sort`) to rank securities. `total_net` is the boards' own "
        "total, which excludes foreign dealers (counted under dealers). For a day's top net "
        "buys or sells page by page, use `rank_institutional_flows`. "
        + INTERNAL_USE.en
        + "\n\n依 TWSE 與 TPEx 公布的內容，三大法人（外資、投信與自營商）每檔證券每日買進、賣出"
        "與買賣超股數，含權證。只能指定一種範圍：`instruments`（最多 50 檔台股股票或 ETF）或 "
        "`symbols`（最多 50 個掛牌代號，例如權證），搭配 `start_date`..`end_date`；或只給 "
        "`trade_date` 取得當天整張表，可依某個買賣超欄位（`sort`）排序以排名證券。`total_net` "
        "是交易所自己的合計，不含外資自營商（計入自營商）。要逐頁查看某日買超或賣超排行，"
        "使用 `rank_institutional_flows`。" + INTERNAL_USE.zh
    ),
    responses=_errors(
        {
            404: [INSTRUMENT_NOT_FOUND, UNKNOWN_INPUTS],
            422: [
                Text(
                    "`QUERY_SCOPE_REQUIRED`: give instruments, symbols or a trade_date.",
                    "`QUERY_SCOPE_REQUIRED`：請給 instruments、symbols 或 trade_date。",
                ),
                Text(
                    "`INVALID_SORT`: sorting by a flow needs a single trade_date.",
                    "`INVALID_SORT`：依買賣超排序需要單一 trade_date。",
                ),
                SELECTOR_ERRORS,
                DATASET_NOT_AVAILABLE,
                INVALID_DATE_RANGE,
                INVALID_CURSOR,
            ],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def list_institutional_flows(
    instruments: Annotated[
        str | None,
        Query(
            description=(
                "Comma-separated TW stocks or ETFs, at most 50, each a FinDB UUID or "
                "`MARKET:SYMBOL`. Do not combine with `symbols`."
                "\n\n以逗號分隔的台股股票或 ETF，最多 50 個，每個是 FinDB UUID 或 "
                "`MARKET:SYMBOL`。不可與 `symbols` 併用。"
            ),
            examples=["TW:2330,TW:0050"],
        ),
    ] = None,
    symbols: Annotated[
        str | None,
        Query(
            description=(
                "Comma-separated listed codes, at most 50, including codes FinDB has no "
                "instrument for, such as warrants. Do not combine with `instruments`."
                "\n\n以逗號分隔的掛牌代號，最多 50 個，可包含 FinDB 沒有標的的代號，例如權證。"
                "不可與 `instruments` 併用。"
            ),
            examples=["2330,030001"],
        ),
    ] = None,
    trade_date: Annotated[
        date | None,
        Query(
            description=(
                "One exchange-local trade date (YYYY-MM-DD). Alone it returns that day's whole "
                "table; with instruments or symbols it limits them to that day."
                "\n\n單一交易所當地交易日（YYYY-MM-DD）。單獨使用時回傳當天整張表；"
                "與 instruments 或 symbols 併用時，將它們限定在當天。"
            ),
            examples=["2026-11-20"],
        ),
    ] = None,
    board: BoardQuery = None,
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    sort: Annotated[
        serve_flows.FlowSort,
        Query(
            description=(
                "`symbol` (default): by trade date, board and code. A net flow (`total_net`, "
                "`foreign_ex_dealer_net`, `investment_trust_net`, `dealer_total_net`) ranks "
                "securities; it needs `trade_date`."
                "\n\n`symbol`（預設）：依交易日、板別與代號排序。買賣超欄位（`total_net`、"
                "`foreign_ex_dealer_net`、`investment_trust_net`、`dealer_total_net`）用來排名"
                "證券；需要 `trade_date`。"
            )
        ),
    ] = "symbol",
    order: Annotated[
        SortDirection,
        Query(
            description=(
                "`desc` (default) or `asc`, for the trade date or the `sort` flow."
                "\n\n`desc`（預設）或 `asc`，作用於交易日或 `sort` 的買賣超欄位。"
            )
        ),
    ] = "desc",
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> InstitutionalFlowListResponse:
    return await serve_flows.list_institutional_flows(
        db,
        instruments_raw=instruments,
        symbols_raw=symbols,
        trade_date=trade_date,
        board=board,
        start_date=start_date,
        end_date=end_date,
        sort=sort,
        order=order,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/institutional-flows/summary",
    response_model=InstitutionalFlowSummaryListResponse,
    operation_id="list_institutional_flow_summary",
    summary="Three institutional investors market totals (TW, TWD) / 三大法人市場合計（台股，新台幣）",
    description=(
        "Daily market totals in TWD bought, sold and net by foreign investors, investment "
        "trusts and securities dealers, as TWSE and TPEx publish them; one row per board and "
        "day. Subtotals a board does not print are added from their parts and marked "
        "`reported: false`. "
        + INTERNAL_USE.en
        + "\n\n依 TWSE 與 TPEx 公布的內容，外資、投信與自營商每日買進、賣出與買賣超的市場合計"
        "金額（TWD）；每個板別每天一列。板別未列出的小計由其組成項目加總，並標示 "
        "`reported: false`。" + INTERNAL_USE.zh
    ),
    responses=_errors(
        {
            422: [DATASET_NOT_AVAILABLE, INVALID_DATE_RANGE, INVALID_CURSOR],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def list_institutional_flow_summary(
    board: BoardQuery = None,
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    order: Annotated[SortDirection, Query(description=ORDER_DESCRIPTION)] = "desc",
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> InstitutionalFlowSummaryListResponse:
    return await serve_flows.list_institutional_flow_summary(
        db,
        board=board,
        start_date=start_date,
        end_date=end_date,
        order=order,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/institutional-flows/rankings",
    response_model=InstitutionalFlowRankingResponse,
    operation_id="rank_institutional_flows",
    summary="Top net buys or sells of the three institutional investors on a date (TW, shares) "
    "/ 某日三大法人買超或賣超排行（台股，股數）",
    description=(
        "Securities of one trade date ranked by an investor's net shares: `side=buy` lists the "
        "largest net buys first, `side=sell` the largest net sells first; securities without "
        "a net buy (or sell) are left out. `investor` picks the net ranked: the three "
        "investors' `total` (default), `foreign` (excluding foreign dealers), "
        "`investment_trust` or `dealer`. Every security the boards list is ranked except "
        "warrants (six-character codes starting with `03`-`08` or `7`), as the exchanges' own "
        "rankings do. Both boards are ranked together unless `board` is given. "
        "`page_size` sets how many securities a page lists (default 10, at most 100); `page` "
        "walks further down the ranking. "
        + INTERNAL_USE.en
        + "\n\n依某個法人別的買賣超股數排名單一交易日的證券：`side=buy` 由買超最多排起，"
        "`side=sell` 由賣超最多排起；沒有買超（或賣超）的證券不列入。`investor` 選擇排名依據："
        "三大法人合計 `total`（預設）、外資 `foreign`（不含外資自營商）、投信 "
        "`investment_trust` 或自營商 `dealer`。和交易所自己的排行一樣，排名權證（`03`～`08` 或 "
        "`7` 開頭的 6 碼代號）以外的所有證券。未指定 `board` 時上市與上櫃一起排。"
        "`page_size` 設定每頁列出幾檔（預設 10，最多 100）；`page` 往下翻排行。" + INTERNAL_USE.zh
    ),
    responses=_errors(
        {
            404: Text(
                "`FLOWS_NOT_PUBLISHED`: no table of `trade_date` is stored for the boards "
                "(a holiday, or not published yet).",
                "`FLOWS_NOT_PUBLISHED`：這些交易所沒有 `trade_date` 的表（休市，或尚未公布）。",
            ),
            422: [DATASET_NOT_AVAILABLE],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def rank_institutional_flows(
    trade_date: Annotated[
        date,
        Query(
            description=(
                "Exchange-local trade date to rank (YYYY-MM-DD).\n\n要排名的交易所當地交易日"
                "（YYYY-MM-DD）。"
            ),
            examples=["2026-11-27"],
        ),
    ],
    side: Annotated[
        FlowRankingSide,
        Query(
            description=(
                "`buy` (default): largest net buys first; `sell`: largest net sells first."
                "\n\n`buy`（預設）：買超最多的排前面；`sell`：賣超最多的排前面。"
            )
        ),
    ] = "buy",
    investor: Annotated[
        FlowRankingInvestor,
        Query(
            description=(
                "Whose net shares rank the securities: `total` (default, the boards' own total), "
                "`foreign` (foreign investors excluding foreign dealers), `investment_trust` or "
                "`dealer` (securities dealers' total)."
                "\n\n排名依據的法人別：`total`（預設，交易所公布的合計）、`foreign`"
                "（外資，不含外資自營商）、`investment_trust`（投信）或 `dealer`（自營商合計）。"
            )
        ),
    ] = "total",
    board: BoardQuery = None,
    page: Annotated[int, Query(ge=1, description=PAGE_DESCRIPTION)] = 1,
    page_size: Annotated[int, _page_size(10, 100)] = 10,
    _: str | None = Depends(verify_paginated_serve_api_key(10)),
    db: AsyncSession = Depends(get_db),
) -> InstitutionalFlowRankingResponse:
    return await serve_flows.rank_institutional_flows(
        db,
        trade_date=trade_date,
        side=side,
        investor=investor,
        board=board,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/corporate-actions",
    response_model=CorporateActionListResponse,
    operation_id="list_corporate_actions",
    summary="Splits and dividends (US equities) / 分割與股息（美股個股）",
    description=(
        "US equity splits, reverse splits and cash dividends by ex-date, as FMP's calendars "
        "list them. Give `instruments` (up to 50 US equities), or `start_date` and `end_date` "
        "for every event whose ex-date falls between them; both together narrow the "
        "instruments to those dates. `action_type` and `action_subtype` narrow the events, "
        "for example `action_subtype=reverse_split` for reverse splits only. Cash amounts are per share as announced, not adjusted "
        "for later splits, and prices from `list_eod` are not adjusted by these events. "
        "Future events may still be revised; an event that left the calendar is returned "
        "only with `include_withdrawn=true`, with `withdrawn_at`."
        "\n\n依 FMP 行事曆列出的美股分割、合併與現金股息，依除權息日排列。可給 `instruments`"
        "（最多 50 檔美股個股），或給 `start_date` 與 `end_date` 取得除權息日落在其間的所有事件；"
        "兩者同時給時，限定這些標的在該期間的事件。`action_type` 與 `action_subtype` 可再篩選事件，"
        "例如 `action_subtype=reverse_split` 只取合併。現金金額是公告當時的每股金額，沒有依之後的"
        "分割調整；`list_eod` 的價格也沒有依這些事件調整。未來的事件仍可能修改；從行事曆消失的"
        "事件只有在 `include_withdrawn=true` 時才回傳，並附上 `withdrawn_at`。"
    ),
    responses=_errors(
        {
            404: [INSTRUMENT_NOT_FOUND, UNKNOWN_INPUTS],
            422: [
                Text(
                    "`QUERY_SCOPE_REQUIRED`: give instruments, or start_date and end_date.",
                    "`QUERY_SCOPE_REQUIRED`：請給 instruments，或給 start_date 與 end_date。",
                ),
                SELECTOR_ERRORS,
                DATASET_NOT_AVAILABLE,
                INVALID_DATE_RANGE,
                INVALID_CURSOR,
            ],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def list_corporate_actions(
    instruments: Annotated[
        str | None,
        Query(
            description=(
                "Comma-separated US equities, at most 50, each a FinDB UUID or `MARKET:SYMBOL`."
                "\n\n以逗號分隔的美股個股，最多 50 個，每個是 FinDB UUID 或 `MARKET:SYMBOL`。"
            ),
            examples=["US:NVDA,US:AAPL"],
        ),
    ] = None,
    action_type: Annotated[
        CorporateActionTypeValue | None,
        Query(
            description=(
                "Only events of this type: `split`, `cash_dividend` or "
                "`special_cash_dividend`."
                "\n\n只回傳此類型的事件：`split`、`cash_dividend` 或 `special_cash_dividend`。"
            )
        ),
    ] = None,
    action_subtype: Annotated[
        CorporateActionSubtypeValue | None,
        Query(
            description=(
                "Only splits of this kind, as the provider classifies them: `forward_split`, "
                "`reverse_split`, `stock_dividend`, `bonus_issue`, `spin_off`, `rights_issue`, "
                "`adr_ratio_change` or `unknown`. Dividends have no subtype, so any value "
                "returns splits only."
                "\n\n只回傳此細分的分割，依來源的分類：`forward_split`（分割）、`reverse_split`（合併）、"
                "`stock_dividend`、`bonus_issue`、`spin_off`、`rights_issue`、`adr_ratio_change` "
                "或 `unknown`。股息沒有細分，所以給任何值都只會回傳分割。"
            ),
            examples=["reverse_split"],
        ),
    ] = None,
    start_date: Annotated[
        date | None,
        Query(
            description=(
                "First ex-date to include, New York date (YYYY-MM-DD)."
                "\n\n要包含的第一個除權息日（紐約日期，YYYY-MM-DD）。"
            ),
            examples=["2026-12-01"],
        ),
    ] = None,
    end_date: Annotated[
        date | None,
        Query(
            description=(
                "Last ex-date to include, New York date (YYYY-MM-DD); may be in the future."
                "\n\n要包含的最後一個除權息日（紐約日期，YYYY-MM-DD）；可以是未來的日期。"
            ),
            examples=["2026-12-31"],
        ),
    ] = None,
    include_withdrawn: Annotated[
        bool,
        Query(
            description=(
                "Also return events that left the provider's calendar (default false)."
                "\n\n一併回傳已從來源行事曆消失的事件（預設 false）。"
            )
        ),
    ] = False,
    order: Annotated[
        SortDirection,
        Query(
            description=(
                "`desc` (default) or `asc`, by ex-date.\n\n`desc`（預設）或 `asc`，依除權息日。"
            )
        ),
    ] = "desc",
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> CorporateActionListResponse:
    return await serve_corporate_actions.list_corporate_actions(
        db,
        instruments_raw=instruments,
        action_type=action_type,
        action_subtype=action_subtype,
        start_date=start_date,
        end_date=end_date,
        include_withdrawn=include_withdrawn,
        order=order,
        cursor=cursor,
        page_size=page_size,
    )


HSIL_USE = Text(
    "For internal use only, as Hang Seng Indexes publishes it.",
    "僅供內部使用，內容依恒生指數公司公布。",
)
INDEX_NOT_FOUND = Text(
    "`INDEX_NOT_FOUND`: no stored index has this code.",
    "`INDEX_NOT_FOUND`：沒有已儲存的指數使用此代碼。",
)
INDEXES_NOT_ACTIVE = Text(
    "`DATASET_NOT_AVAILABLE`: the Hang Seng index feeds are not active.",
    "`DATASET_NOT_AVAILABLE`：恒生指數的資料來源未啟用。",
)
IndexCodePath = Annotated[
    str,
    Path(
        description="HSIL index code: `00001.00` HSI, `00001.01`-`.04` its sub-indexes, "
        "`00011.00` HSCI, `00011.01`-`.14` its HSICS industry indexes. See `list_indexes`."
        "\n\nHSIL 指數代碼：`00001.00` 恒生指數（HSI），`00001.01`-`.04` 為其分類指數，"
        "`00011.00` 恒生綜合指數（HSCI），`00011.01`-`.14` 為其 HSICS 行業指數。"
        "見 `list_indexes`。",
        examples=["00011.08"],
    ),
]
AsOfQuery = Annotated[
    date | None,
    Query(
        description="Hong Kong date the list is for (YYYY-MM-DD); today in Hong Kong when omitted."
        "\n\n名單所屬的香港日期（YYYY-MM-DD）；省略時為香港的今天。",
        examples=["2026-11-27"],
    ),
]


@router.get(
    "/indexes",
    response_model=IndexListResponse,
    operation_id="list_indexes",
    summary="Hang Seng indexes FinDB keeps constituents of (HK) / FinDB 保存成分股的恒生指數（港股）",
    description=(
        "HSI with its four sub-indexes and HSCI with its twelve HSICS industry indexes: code, "
        "names, parent, industry, the earliest published change, the first and latest stored "
        "constituent report and the current constituent count. "
        + HSIL_USE.en
        + "\n\n恒生指數及其四個分類指數，以及恒生綜合指數及其十二個 HSICS 行業指數：代碼、名稱、"
        "上層指數、行業、最早公布的變動、第一份與最新一份已儲存的成分股報表，以及目前成分股數量。"
        + HSIL_USE.zh
    ),
    responses=_errors({422: INDEXES_NOT_ACTIVE, 503: LOOKUP_ERRORS}),
)
async def list_indexes(
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(_lookup_db),
) -> IndexListResponse:
    return await serve_indexes.list_indexes(db)


@router.get(
    "/indexes/{code}/constituents",
    response_model=IndexConstituentListResponse,
    operation_id="list_index_constituents",
    summary="Constituents of a Hang Seng index on a date (HK) / 恒生指數某日的成分股（港股）",
    description=(
        "Every constituent on `as_of` with the date it joined, its FinDB instrument when known, "
        "and its weight and close from the latest stored report on or before `as_of` "
        "(`weights_date`). From the series' first stored report the list is the reports' own; "
        "before it, it is rolled back from HSIL's published changes (`derived: true`). "
        + HSIL_USE.en
        + "\n\n`as_of` 當天的每檔成分股，附加入日期、已知時的 FinDB 標的，以及 `as_of` 當天或"
        "之前最新一份已儲存報表中的權重與收盤價（`weights_date`）。從該系列第一份已儲存報表起，"
        "名單取自報表本身；在那之前，依 HSIL 公布的變動回推（`derived: true`）。" + HSIL_USE.zh
    ),
    responses=_errors(
        {
            404: INDEX_NOT_FOUND,
            422: [
                INDEXES_NOT_ACTIVE,
                Text(
                    "`DATE_BEFORE_HISTORY`: `as_of` is before the index's earliest published "
                    "change (`details.history_start`).",
                    "`DATE_BEFORE_HISTORY`：`as_of` 早於該指數最早公布的變動"
                    "（`details.history_start`）。",
                ),
            ],
            503: CONFIGURATION_INVALID,
        }
    ),
)
async def list_index_constituents(
    code: IndexCodePath,
    as_of: AsOfQuery = None,
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(get_db),
) -> IndexConstituentListResponse:
    return await serve_indexes.list_index_constituents(db, code=code, as_of=as_of)


@router.get(
    "/indexes/{code}/changes",
    response_model=IndexChangeListResponse,
    operation_id="list_index_changes",
    summary="Constituent changes of a Hang Seng index (HK) / 恒生指數的成分股變動（港股）",
    description=(
        "Every effective addition and deletion HSIL lists for the index, newest first, back "
        "to 2008 or the index's launch, with the constituent count after each date. "
        + HSIL_USE.en
        + "\n\nHSIL 為該指數列出的每筆生效的納入與剔除，最新在前，回溯至 2008 年或指數推出時，"
        "並附每個日期之後的成分股數量。" + HSIL_USE.zh
    ),
    responses=_errors(
        {
            404: INDEX_NOT_FOUND,
            422: [INDEXES_NOT_ACTIVE, INVALID_DATE_RANGE, INVALID_CURSOR],
            503: CONFIGURATION_INVALID,
        },
        paginated=True,
    ),
)
async def list_index_changes(
    code: IndexCodePath,
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(200, 2500)] = 200,
    _: str | None = Depends(verify_paginated_serve_api_key(200)),
    db: AsyncSession = Depends(get_db),
) -> IndexChangeListResponse:
    return await serve_indexes.list_index_changes(
        db,
        code=code,
        start_date=start_date,
        end_date=end_date,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/classifications/hsics",
    response_model=HsicsClassificationListResponse,
    operation_id="list_hsics_classifications",
    summary="HSICS industry of Hong Kong stocks on a date (HK) / 港股某日的 HSICS 行業（港股）",
    description=(
        "The Hang Seng Industry Classification of each HSCI constituent on `as_of`, from the "
        "HSCI industry index it belongs to (only HSCI constituents are classified; 12 "
        "industries). Filter by `industry` or `symbols`. "
        + HSIL_USE.en
        + "\n\n每檔恒生綜合指數成分股在 `as_of` 當天的恒生行業分類，取自它所屬的 HSCI 行業指數"
        "（只有 HSCI 成分股有分類；共 12 個行業）。可依 `industry` 或 `symbols` 篩選。"
        + HSIL_USE.zh
    ),
    responses=_errors(
        {
            422: [
                INDEXES_NOT_ACTIVE,
                Text(
                    "`INVALID_SYMBOLS`: give 1 to 50 distinct HKEX stock codes.",
                    "`INVALID_SYMBOLS`：請給 1 到 50 個不重複的港交所股票代號。",
                ),
            ],
            503: CONFIGURATION_INVALID,
        }
    ),
)
async def list_hsics_classifications(
    as_of: AsOfQuery = None,
    industry: Annotated[
        str | None,
        Query(
            description=(
                "Two-digit HSICS industry code, e.g. `50` Financials, `70` IT."
                "\n\n兩位數 HSICS 行業代碼，例如 `50` 金融業、`70` 資訊科技業。"
            ),
            examples=["50"],
        ),
    ] = None,
    symbols: Annotated[
        str | None,
        Query(
            description=(
                "Comma-separated HKEX stock codes, at most 50 (leading zeros optional)."
                "\n\n以逗號分隔的港交所股票代號，最多 50 個（開頭的零可省略）。"
            ),
            examples=["00005,700"],
        ),
    ] = None,
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(get_db),
) -> HsicsClassificationListResponse:
    return await serve_indexes.list_hsics_classifications(
        db, as_of=as_of, industry=industry, symbols=symbols
    )


@router.get(
    "/panels",
    response_model=PanelTableListResponse,
    operation_id="list_panel_tables",
    summary="Daily panel tables / 每日面板表清單",
    description=(
        "Lists the daily panel tables (margin trading, securities lending, foreign "
        "shareholding, valuation ratios and similar per-security daily statistics of the TW "
        "market) with each table's fields, units and stored dates. Call this first, then "
        "`list_panel_rows` with a table name. Quantities keep the publisher's unit, which "
        "differs between tables (lots in one, shares in another); read each field's `unit`."
        "\n\n列出每日面板表（台股的融資融券、借券、外資持股、本益比等逐證券的每日統計），"
        "以及每張表的欄位、單位與已儲存的日期。先呼叫這個端點，再以表名呼叫 `list_panel_rows`。"
        "數量維持發布者的單位，各表不同（有的是張、有的是股）；請看每個欄位的 `unit`。"
    ),
    responses=_errors({503: CONFIGURATION_INVALID}),
)
async def get_panel_tables(
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(get_db),
) -> PanelTableListResponse:
    return await serve_panels.list_panel_tables(db)


@router.get(
    "/panels/{table}",
    response_model=PanelRowListResponse,
    operation_id="list_panel_rows",
    summary="Rows of a daily panel table / 每日面板表的資料列",
    description=(
        "Rows of one panel table from `list_panel_tables`. Give exactly one of: `symbol`, for "
        "that security's rows over dates, oldest first (`start_date` and `end_date` go "
        "together, at most 366 calendar days; without them the latest stored date is returned, "
        "see `range`); or `date`, for every symbol of that date, ordered by symbol. `fields` "
        "limits the returned values. A date has a row for a symbol only when the publisher "
        "gave it a value. Always needs an API key; follow `pagination.next_cursor` until it "
        "is null."
        "\n\n`list_panel_tables` 所列某一張面板表的資料列。`symbol` 與 `date` 擇一："
        "給 `symbol` 時回傳該證券各日期的資料列，最舊在前（`start_date` 與 `end_date` 須一起給，"
        "最多 366 個日曆日；不給時回傳最新已儲存日期，見 `range`）；給 `date` 時回傳該日期所有代號，"
        "依代號排序。`fields` 可只取部分欄位。發布者對某代號有值的日期才有資料列。"
        "一律需要 API key；依 `pagination.next_cursor` 翻頁直到它為 null。"
    ),
    responses=_errors(
        {
            404: PANEL_TABLE_NOT_FOUND,
            422: [
                Text(
                    "`QUERY_SCOPE_REQUIRED`: give `symbol` or `date`, not both.",
                    "`QUERY_SCOPE_REQUIRED`：請給 `symbol` 或 `date`，不可同時給。",
                ),
                INVALID_DATE_RANGE,
                INVALID_CURSOR,
            ],
            503: [CONFIGURATION_INVALID, PANEL_UNAVAILABLE],
        },
        paginated=True,
        key_required=True,
    ),
)
async def get_panel_rows(
    table: Annotated[
        str,
        Path(
            pattern=r"^[a-z][a-z0-9_]{0,63}$",
            description=(
                "Table name from `list_panel_tables`.\n\n`list_panel_tables` 回傳的表名。"
            ),
            examples=["margin_transactions"],
        ),
    ],
    symbol: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=100,
            description=(
                "Security code (or series name) whose rows over dates to return. Give this or "
                "`date`, not both."
                "\n\n要查詢各日期資料列的證券代號（或序列名稱）。與 `date` 擇一。"
            ),
            examples=["2330"],
        ),
    ] = None,
    data_date: Annotated[
        date | None,
        Query(
            alias="date",
            description=(
                "Exchange-local data date (YYYY-MM-DD) whose every symbol to return. Give "
                "this or `symbol`, not both."
                "\n\n要查詢所有代號的交易所當地資料日（YYYY-MM-DD）。與 `symbol` 擇一。"
            ),
            examples=["2026-12-08"],
        ),
    ] = None,
    start_date: StartDateQuery = None,
    end_date: EndDateQuery = None,
    fields: Annotated[
        list[str] | None,
        Query(
            max_length=64,
            description=(
                "Field names to return (repeat the parameter); all fields when omitted."
                "\n\n要回傳的欄位名稱（重複帶此參數）；省略時回傳全部欄位。"
            ),
            examples=[["margin_balance", "short_balance"]],
        ),
    ] = None,
    cursor: CursorQuery = None,
    page_size: Annotated[int, _page_size(200, 1000)] = 200,
    _: str = Depends(require_intraday_serve_api_key(200, cost=lambda page_size: 1)),
    db: AsyncSession = Depends(get_db),
) -> PanelRowListResponse:
    return await serve_panels.list_panel_rows(
        db,
        table=table,
        symbol=symbol,
        data_date=data_date,
        start_date=start_date,
        end_date=end_date,
        fields=fields,
        cursor=cursor,
        page_size=page_size,
    )


@router.get(
    "/calendar/years/{market}/{year}",
    response_model=PublishedCalendarYearEnvelope,
    operation_id="get_calendar_year",
    summary="Trading calendar of one whole year / 單一整年的交易日曆",
    description=(
        "Every date of one calendar year for one market, with open/closed status and session "
        "times. Always needs an API key. For a date range use `list_calendar_days`."
        "\n\n單一市場一整個日曆年的每個日期，附開市／休市狀態與交易時段時間。一律需要 API key。"
        "日期範圍請用 `list_calendar_days`。"
    ),
    responses=_errors(
        {
            422: Text(
                "Also for an unsupported market or year.",
                "不支援的市場或年份也會回傳此錯誤。",
            )
        },
        key_required=True,
    ),
)
async def get_published_calendar_year(
    market: Annotated[str, Path(description=CALENDAR_MARKET_DESCRIPTION)],
    year: Annotated[int, Path(description="Calendar year, e.g. 2026.\n\n日曆年，例如 2026。")],
    _: str = Depends(require_serve_api_key),
    db: AsyncSession = Depends(get_db),
) -> PublishedCalendarYearEnvelope:
    try:
        year_data = await published_calendar_year(db, market, year)
    except ValueError as exc:
        raise serve_error(422, "INVALID_PARAMETER", str(exc)) from exc
    return PublishedCalendarYearEnvelope(
        data=PublishedCalendarYearResponse(
            **{
                **year_data,
                "days": [CalendarResponse(**day) for day in year_data["days"]],
            }
        )
    )


@router.get(
    "/calendar",
    response_model=CalendarListResponse,
    operation_id="list_calendar_days",
    summary="Trading calendar for a date range / 日期範圍內的交易日曆",
    description=(
        "Dates of one market's trading calendar, oldest first; filter with `is_open=true` "
        "to get trading days only. Without dates the current year is returned; a range may "
        "cover at most 3661 dates. Uses page-number pagination with totals."
        "\n\n單一市場交易日曆的日期，最舊在前；以 `is_open=true` 篩選可只取交易日。不給日期時"
        "回傳今年；範圍最多 3661 個日期。使用頁碼分頁，並回傳總數。"
    ),
    responses=_errors(
        {
            422: [
                Text("Also for an unsupported market.", "不支援的市場也會回傳此錯誤。"),
                INVALID_DATE_RANGE,
            ]
        },
        paginated=True,
    ),
)
async def get_calendar(
    market: Annotated[str, Query(description=CALENDAR_MARKET_DESCRIPTION, examples=["TW"])],
    start_date: Annotated[
        date | None,
        Query(
            description="First date to include (YYYY-MM-DD).\n\n要包含的第一個日期（YYYY-MM-DD）。"
        ),
    ] = None,
    end_date: Annotated[
        date | None,
        Query(
            description="Last date to include (YYYY-MM-DD).\n\n要包含的最後一個日期（YYYY-MM-DD）。"
        ),
    ] = None,
    is_open: Annotated[
        bool | None,
        Query(
            description=(
                "true: trading days only; false: closed days only."
                "\n\ntrue：只列交易日；false：只列休市日。"
            )
        ),
    ] = None,
    page: Annotated[int, Query(ge=1, description=PAGE_DESCRIPTION)] = 1,
    page_size: Annotated[int, _page_size(100, 1000)] = 100,
    _: str | None = Depends(verify_paginated_serve_api_key(100)),
    db: AsyncSession = Depends(get_db),
) -> CalendarListResponse:
    return await serve_queries.list_calendar(
        db,
        market=market,
        start_date=start_date,
        end_date=end_date,
        is_open=is_open,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/market-freshness",
    response_model=MarketFreshnessSummaryListResponse,
    operation_id="list_market_freshness",
    summary="How up to date each market's data is / 各市場資料的新鮮度",
    description=(
        "For each market: the trade date that should be available by now, the latest date "
        "that is fully available, and whether today's update is fresh, partial or late. Use "
        "it to tell a user whether the latest close is already in FinDB."
        "\n\n每個市場：目前應已可取得的交易日、最新完整可取得的日期，以及今天的更新是已更新、"
        "部分更新還是延遲。用它告訴使用者最新收盤價是否已在 FinDB。"
    ),
    responses=_errors(),
)
async def get_market_freshness(
    market: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=10,
            description="Only this market, e.g. `TW`.\n\n只列此市場，例如 `TW`。",
        ),
    ] = None,
    _: str | None = Depends(verify_serve_api_key),
    db: AsyncSession = Depends(get_db),
) -> MarketFreshnessSummaryListResponse:
    rows = await list_market_freshness(db, market=market)
    return MarketFreshnessSummaryListResponse(
        data=[
            MarketFreshnessSummaryResponse(
                market=row.market,
                slot_id=cast(CanonicalSlotId, row.slot_id),
                scheduled_local_time=row.scheduled_local_time,
                timezone=row.timezone,
                status="partial" if row.status == "pending_complement" else row.status,
                expected_data_date=row.expected_data_date,
                coverage_data_date=row.coverage_data_date,
                last_successful_update_at=row.last_successful_update_at,
                last_complete_at=row.last_complete_at,
                next_scheduled_at=row.next_scheduled_at,
                feed_count=row.feed_count,
                fresh_feed_count=row.fresh_feed_count,
                late_feed_count=row.late_feed_count,
            )
            for row in rows
        ]
    )
