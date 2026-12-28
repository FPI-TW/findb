"""Typed response contracts for the canonical read-only Serve API.

Every field carries an English description, followed by the same text in
Traditional Chinese: clients generate LLM tool definitions from the published
OpenAPI document, so the schema text is the documentation an agent reads.

每個欄位都有英文說明，後接同內容的繁體中文：用戶端會從發布的 OpenAPI 文件產生
LLM tool 定義，所以 schema 文字就是 agent 讀到的說明文件。
"""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import PaginationInfo
from app.services.slot_identity import CanonicalSlotId

SortDirection = Literal["asc", "desc"]
EODFlag = Literal["split_unverified", "price_jump", "hkex_unverified"]
EOD_FLAGS = (
    "Open quality flags of this bar; null when it has none. `split_unverified`: a split "
    "took effect after this date and the stored values were fetched after it without being "
    "verified, so they may be adjusted for that split; it also marks a bar whose prices were "
    "verified from the provider's two readings while its volume could not be. `price_jump`: the close moved at "
    "least 1.8 times from the previous bar with no split to explain it. The bar is kept as "
    "stored; a later verified write clears the flag. `hkex_unverified` marks historical Hong Kong bars without an official quote."
    "\n\n這根日線尚未解除的品質標記；沒有時為 null。`split_unverified`：這天之後有分割生效，"
    "而存的值是在分割後才抓、且未經核對，可能已依該分割調整；價格已由來源的兩份讀數核對、"
    "但成交量無法核對的日線也會標記。`price_jump`：收盤相對前一根"
    "日線變動達 1.8 倍以上，卻沒有分割可以解釋。日線照原值保留；之後核對通過的寫入會解除標記。`hkex_unverified` 表示歷史港股日線尚未經港交所核對。"
)
InstrumentSort = Literal[
    "relevance",
    "market",
    "symbol",
    "name",
    "asset_class",
    "currency",
    "status",
    "eod_first_date",
    "eod_latest_date",
    "eod_latest_close",
    "minute_first_bar_at",
    "minute_latest_bar_at",
    "minute_latest_close",
    "futures_first_date",
    "futures_latest_date",
]

VolumeUnit = Literal["share", "lot", "contract", "provider_defined"]
VOLUME_UNIT = (
    "`share`: shares; `lot`: board lots of 1,000 shares; `contract`: futures contracts; "
    "`provider_defined`: the provider's own figure (indices), not comparable across instruments."
)
VOLUME_UNIT_ZH = (
    "`share`：股；`lot`：張（每張 1,000 股）；`contract`：期貨合約口數；"
    "`provider_defined`：供應商自己的數值（指數），不同標的之間無法比較。"
)

INSTRUMENT_ID = "FinDB instrument UUID; use it with the data endpoints.\n\nFinDB 標的 UUID；呼叫資料端點時使用。"
MARKET = "Market code, e.g. `TW`, `US`, `HK`.\n\n市場代碼，例如 `TW`、`US`、`HK`。"
SYMBOL_EN = "Exchange symbol in FinDB form, e.g. `2330` (TW), `AAPL` (US), `00700` (HK)."
SYMBOL_ZH = "FinDB 格式的交易所代號，例如 `2330`（TW）、`AAPL`（US）、`00700`（HK）。"
SYMBOL = f"{SYMBOL_EN}\n\n{SYMBOL_ZH}"
TRADE_DATE = "Exchange-local trading date (YYYY-MM-DD).\n\n交易日（交易所當地日期，YYYY-MM-DD）。"
SOURCE = (
    "Provider the row's values came from, e.g. `finlab`, `twelve_data`, `factset`."
    "\n\n此資料列數值來源的供應商，例如 `finlab`、`twelve_data`、`factset`。"
)
SOURCE_FETCHED_AT = "UTC time the provider data was fetched.\n\n抓取供應商資料的時間（UTC）。"
ASOF_TS = "UTC time the provider says the values are as of.\n\n供應商標示的數值基準時間（UTC）。"
CREATED_AT = "UTC time FinDB first stored this row.\n\nFinDB 首次儲存此資料列的時間（UTC）。"
UPDATED_AT = "UTC time FinDB last changed this row.\n\nFinDB 最後一次變更此資料列的時間（UTC）。"
UNADJUSTED_PRICE = "price as traded, not adjusted for splits or dividends"
UNADJUSTED_PRICE_ZH = "實際成交價，未經股票分割或股利還原"
SUCCESS = "Always true on success.\n\n成功時一律為 true。"
CURSOR_PAGINATION = "Cursor pagination.\n\n游標分頁。"


class ServeErrorDetail(BaseModel):
    code: str = Field(
        description=(
            "Stable machine-readable error code; branch on this, not on `message`. "
            "Examples: `INVALID_PARAMETER`, `INSTRUMENT_NOT_FOUND`, `DATASET_NOT_AVAILABLE`, "
            "`API_KEY_REQUIRED`, `API_KEY_INVALID`, `SCOPE_REQUIRED`, "
            "`PAGE_SIZE_EXCEEDS_KEY_LIMIT`, `RATE_LIMITED`."
            "\n\n穩定、供程式判讀的錯誤代碼；請依此判斷分支，不要依 `message`。"
            "例如：`INVALID_PARAMETER`、`INSTRUMENT_NOT_FOUND`、`DATASET_NOT_AVAILABLE`、"
            "`API_KEY_REQUIRED`、`API_KEY_INVALID`、`SCOPE_REQUIRED`、"
            "`PAGE_SIZE_EXCEEDS_KEY_LIMIT`、`RATE_LIMITED`。"
        )
    )
    message: str = Field(
        description="Human-readable explanation of the error.\n\n給人閱讀的錯誤說明。"
    )
    details: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Extra context when available, e.g. `errors` (one entry per invalid parameter "
            "with `location`, `param` and `reason`), `limit`, `scope`, or "
            "`retry_after_seconds`."
            "\n\n可取得時附上的額外資訊，例如 `errors`（每個無效參數一筆，含 `location`、"
            "`param` 與 `reason`）、`limit`、`scope` 或 `retry_after_seconds`。"
        ),
    )


class ServeErrorResponse(BaseModel):
    """Body of every Serve error response.

    所有 Serve 錯誤回應的內容。
    """

    detail: ServeErrorDetail = Field(description="The error.\n\n錯誤內容。")


class EODCoverageResponse(BaseModel):
    first_date: date = Field(description="First trade date stored.\n\n已儲存的第一個交易日。")
    latest_date: date = Field(description="Latest trade date stored.\n\n已儲存的最新交易日。")
    latest_close: Decimal | None = Field(
        default=None,
        description=(
            "Close on `latest_date`; null for futures products."
            "\n\n`latest_date` 的收盤價；期貨商品為 null。"
        ),
    )


class MinuteCoverageResponse(BaseModel):
    first_bar_at: datetime = Field(
        description=(
            "UTC start of the first stored legacy minute bar."
            "\n\n已儲存的第一根舊版分 K 的開始時間（UTC）。"
        )
    )
    latest_bar_at: datetime = Field(
        description=(
            "UTC start of the latest stored legacy minute bar."
            "\n\n已儲存的最新一根舊版分 K 的開始時間（UTC）。"
        )
    )
    latest_close: Decimal = Field(
        description="Close of the latest legacy minute bar.\n\n最新一根舊版分 K 的收盤價。"
    )


class IntradayCoverageResponse(BaseModel):
    """Exchange-local trade dates of the first and latest stored day.

    已儲存的第一天與最新一天的交易日（交易所當地日期）。
    """

    first_date: date = Field(
        description=(
            "First exchange-local trade date stored.\n\n已儲存的第一個交易日（交易所當地日期）。"
        )
    )
    latest_date: date = Field(
        description=(
            "Latest exchange-local trade date stored.\n\n已儲存的最新交易日（交易所當地日期）。"
        )
    )


class TradeDateCoverageResponse(BaseModel):
    """First and latest trade date stored in a daily table.

    每日資料表已儲存的第一個與最新交易日。
    """

    first_date: date = Field(description="First trade date stored.\n\n已儲存的第一個交易日。")
    latest_date: date = Field(description="Latest trade date stored.\n\n已儲存的最新交易日。")


class InstrumentCoverageResponse(BaseModel):
    """Which data each endpoint holds for the instrument; null means none.

    各端點為此標的保存的資料；null 表示沒有。
    """

    eod: EODCoverageResponse | None = Field(
        default=None,
        description="Daily bars served by `list_eod`.\n\n由 `list_eod` 提供的日 K。",
    )
    minute: MinuteCoverageResponse | None = Field(
        default=None,
        description=(
            "Legacy one-minute bars served by `list_minute_bars` (history only)."
            "\n\n由 `list_minute_bars` 提供的舊版 1 分 K（僅歷史資料）。"
        ),
    )
    futures: EODCoverageResponse | None = Field(
        default=None,
        description=(
            "Futures contract quotes served by `list_futures_eod`."
            "\n\n由 `list_futures_eod` 提供的期貨合約行情。"
        ),
    )
    intraday_bars: IntradayCoverageResponse | None = Field(
        default=None,
        description=(
            "Intraday bars served by `list_intraday_bars`."
            "\n\n由 `list_intraday_bars` 提供的盤中 K 線。"
        ),
    )
    intraday_ticks: IntradayCoverageResponse | None = Field(
        default=None,
        description=(
            "Trade ticks served by `list_intraday_ticks`."
            "\n\n由 `list_intraday_ticks` 提供的逐筆成交。"
        ),
    )
    exchange_quotes: TradeDateCoverageResponse | None = Field(
        default=None,
        description=(
            "Exchange official daily quotation rows served by `list_exchange_quotes`."
            "\n\n由 `list_exchange_quotes` 提供的交易所官方每日行情。"
        ),
    )
    institutional_flows: TradeDateCoverageResponse | None = Field(
        default=None,
        description=(
            "Three institutional investors flows served by `list_institutional_flows`."
            "\n\n由 `list_institutional_flows` 提供的三大法人買賣超。"
        ),
    )


class SymbolChangeLinkResponse(BaseModel):
    """The same listing as another instrument, under its other symbol (#919).

    同一個掛牌以另一個代號存成的標的（#919）。
    """

    instrument_id: UUID = Field(description=INSTRUMENT_ID)
    symbol: str = Field(description=SYMBOL_EN + "\n\n" + SYMBOL_ZH)
    effective_date: date = Field(
        description=(
            "First trade date under the newer of the two symbols."
            "\n\n兩個代號中較新者的第一個交易日。"
        )
    )


class InstrumentResponse(BaseModel):
    instrument_id: UUID = Field(description=INSTRUMENT_ID)
    asset_class: str = Field(
        description=(
            "Asset class, e.g. `equity`, `etf`, `index`, `future`."
            "\n\n資產類別，例如 `equity`、`etf`、`index`、`future`。"
        )
    )
    market: str = Field(description=MARKET)
    symbol: str = Field(
        description=(
            SYMBOL_EN + " For TW futures this is the product code, e.g. `TX`."
            "\n\n" + SYMBOL_ZH + "台灣期貨則為商品代碼，例如 `TX`。"
        )
    )
    name: str | None = Field(
        default=None,
        description="Instrument name as the provider gives it.\n\n供應商提供的標的名稱。",
    )
    currency: str | None = Field(
        default=None, description="ISO 4217 quote currency.\n\nISO 4217 報價幣別。"
    )
    timezone: str | None = Field(
        default=None, description="IANA timezone; often null.\n\nIANA 時區；常為 null。"
    )
    status: str = Field(description="Listing status, e.g. `active`.\n\n上市狀態，例如 `active`。")
    listed_date: date | None = Field(
        default=None, description="Listing date; often null.\n\n上市日期；常為 null。"
    )
    delisted_date: date | None = Field(
        default=None, description="Delisting date; often null.\n\n下市日期；常為 null。"
    )
    coverage: InstrumentCoverageResponse = Field(
        description=(
            "Stored date range per data type; use it to pick an endpoint and dates."
            "\n\n各資料類型已儲存的日期範圍；用來選擇端點與日期。"
        )
    )
    renamed_from: SymbolChangeLinkResponse | None = Field(
        default=None,
        description=(
            "The instrument this listing was before it changed to this symbol; its data "
            "before `effective_date` is served under that instrument. Null without a "
            "recorded change."
            "\n\n此掛牌改用本代號之前的標的；`effective_date` 以前的資料在該標的下提供。"
            "沒有改代號紀錄時為 null。"
        ),
    )
    renamed_to: SymbolChangeLinkResponse | None = Field(
        default=None,
        description=(
            "The instrument this listing became when it changed from this symbol; its data "
            "from `effective_date` is served under that instrument. Null without a recorded "
            "change."
            "\n\n此掛牌由本代號改名後的標的；`effective_date` 起的資料在該標的下提供。"
            "沒有改代號紀錄時為 null。"
        ),
    )


class InstrumentFacetsResponse(BaseModel):
    markets: list[str] = Field(
        description=("Markets present in the active catalog.\n\n啟用中標的目錄裡出現的市場。")
    )
    asset_classes: list[str] = Field(
        description=(
            "Asset classes present in the active catalog.\n\n啟用中標的目錄裡出現的資產類別。"
        )
    )
    statuses: list[str] = Field(
        description=(
            "Instrument statuses present in the active catalog.\n\n啟用中標的目錄裡出現的標的狀態。"
        )
    )


class InstrumentListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[InstrumentResponse] = Field(description="Instruments on this page.\n\n本頁的標的。")
    pagination: PaginationInfo = Field(
        description="Page-number pagination with totals.\n\n含總數的頁碼分頁。"
    )
    facets: InstrumentFacetsResponse = Field(
        description=(
            "Filter values available across the whole catalog.\n\n整個標的目錄可用的篩選值。"
        )
    )


class InstrumentResolution(BaseModel):
    input: str = Field(description="The value as the caller sent it.\n\n呼叫端送出的原始值。")
    market: str = Field(description="Market the value was looked up in.\n\n查找此值所用的市場。")
    symbol: str = Field(
        description=(
            "Symbol as FinDB stores it, e.g. `00700` for an input of `HK:700`."
            "\n\nFinDB 儲存的代號，例如輸入 `HK:700` 時為 `00700`。"
        )
    )
    status: Literal["resolved", "ambiguous", "not_found", "not_available"] = Field(
        description=(
            "`resolved`: exactly one match. `ambiguous`: several asset classes share the "
            "symbol; pick one `instrument_id` from `matches`. `not_found`: FinDB has no such "
            "instrument. `not_available`: the instrument exists but FinDB serves no data for it."
            "\n\n`resolved`：恰好一筆符合。`ambiguous`：多個資產類別共用此代號；"
            "請從 `matches` 選一個 `instrument_id`。`not_found`：FinDB 沒有此標的。"
            "`not_available`：標的存在，但 FinDB 未提供它的資料。"
        )
    )
    matches: list[InstrumentResponse] = Field(
        description=(
            "Matching instruments with their coverage; empty unless resolved or ambiguous."
            "\n\n符合的標的及其資料涵蓋範圍；除非為 resolved 或 ambiguous，否則為空。"
        )
    )


class InstrumentResolveResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[InstrumentResolution] = Field(
        description=(
            "One entry per distinct input, in request order.\n\n每個不重複的輸入一筆，依請求順序。"
        )
    )


class InstrumentDetailResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: InstrumentResponse = Field(description="The instrument.\n\n該標的。")


class DatasetCoverageResponse(BaseModel):
    coverage_start_date: date | None = Field(
        default=None,
        description=(
            "Earliest trade date stored; null when empty."
            "\n\n已儲存的最早交易日；沒有資料時為 null。"
        ),
    )
    coverage_end_date: date | None = Field(
        default=None,
        description=(
            "Latest trade date stored; null when empty.\n\n已儲存的最新交易日；沒有資料時為 null。"
        ),
    )
    instrument_count: int = Field(
        description=(
            "Number of instruments with stored data; for institutional flows by security, "
            "the securities in the latest table."
            "\n\n有已儲存資料的標的數；三大法人個股表為最新一天報表的證券數。"
        )
    )


class DatasetResponse(BaseModel):
    dataset_key: str = Field(
        description=(
            "Stable dataset identifier, e.g. `tw_equity_eod`."
            "\n\n穩定的資料集識別碼，例如 `tw_equity_eod`。"
        )
    )
    display_name: str = Field(description="Short human-readable name.\n\n簡短、給人閱讀的名稱。")
    market: str = Field(description=MARKET)
    asset_class: str = Field(
        description=(
            "Asset class, e.g. `equity`, `etf`, `index`, `future`."
            "\n\n資產類別，例如 `equity`、`etf`、`index`、`future`。"
        )
    )
    frequency: Literal["daily", "minute", "tick"] = Field(
        description="Sampling frequency.\n\n取樣頻率。"
    )
    data_kind: Literal[
        "eod",
        "futures_eod",
        "intraday_bars",
        "intraday_ticks",
        "exchange_quotes",
        "institutional_flows",
        "institutional_flow_summary",
        "corporate_actions",
    ] = Field(
        description=(
            "Kind of data; `operation_id` names the endpoint that serves it. "
            "`exchange_quotes` is the exchange's official daily report (HKEX), whose values "
            "also correct the `eod` rows. `institutional_flows` and "
            "`institutional_flow_summary` are a TW exchange's three institutional investors "
            "tables (per security in shares, and market totals in TWD). `corporate_actions` "
            "are US equity splits and dividends by ex-date."
            "\n\n資料種類；`operation_id` 是提供此資料的端點。"
            "`exchange_quotes` 是交易所的官方每日報表（HKEX），其數值也會修正 `eod` 的資料列。"
            "`institutional_flows` 與 `institutional_flow_summary` 是台灣的交易所發布的"
            "三大法人買賣超表（個股以股數計，市場合計以新台幣計）。`corporate_actions` 是"
            "依除權息日排列的美股分割與股息。"
        )
    )
    interval: Literal["1d", "1m", "tick"] = Field(
        description="Native bar interval.\n\n原生 K 線週期。"
    )
    operation_id: str = Field(
        description=(
            "Operation that serves the data, e.g. `list_eod` or `list_intraday_bars`."
            "\n\n提供此資料的操作，例如 `list_eod` 或 `list_intraday_bars`。"
        )
    )
    volume_unit: VolumeUnit = Field(
        description=(
            f"Unit of `volume` in this dataset. {VOLUME_UNIT}"
            f"\n\n本資料集 `volume` 的單位。{VOLUME_UNIT_ZH}"
        )
    )
    availability: Literal["available", "configured_empty"] = Field(
        description=(
            "`configured_empty` means the dataset is active but holds no rows yet."
            "\n\n`configured_empty` 表示資料集已啟用，但尚無任何資料列。"
        )
    )
    coverage: DatasetCoverageResponse = Field(
        description="Stored date range and size.\n\n已儲存的日期範圍與資料量。"
    )


class DatasetListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[DatasetResponse] = Field(description="Every active dataset.\n\n所有啟用中的資料集。")


class CursorPaginationInfo(BaseModel):
    page_size: int = Field(
        description="Maximum rows requested for this page.\n\n本頁要求的最多筆數。"
    )
    next_cursor: str | None = Field(
        default=None,
        description=(
            "Opaque cursor for the next page; pass it back unchanged with the same other "
            "parameters. Null when there are no more rows. A page may hold fewer rows than "
            "`page_size` and still have a next page."
            "\n\n下一頁的不透明游標；請原封不動帶回，其他參數保持相同。"
            "沒有更多資料列時為 null。一頁的筆數可能少於 `page_size`，但仍有下一頁。"
        ),
    )


class EODResponse(BaseModel):
    instrument_id: UUID = Field(description=INSTRUMENT_ID)
    symbol: str = Field(description=SYMBOL)
    name: str | None = Field(default=None, description="Instrument name.\n\n標的名稱。")
    market: str = Field(description=MARKET)
    currency: str | None = Field(
        default=None,
        description=(
            "ISO 4217 currency of prices and turnover.\n\n價格與成交金額的 ISO 4217 幣別。"
        ),
    )
    trade_date: date = Field(description=TRADE_DATE)
    open: Decimal | None = Field(
        default=None,
        description=f"Opening {UNADJUSTED_PRICE}.\n\n開盤價，為{UNADJUSTED_PRICE_ZH}。",
    )
    high: Decimal | None = Field(
        default=None,
        description=f"Highest {UNADJUSTED_PRICE}.\n\n最高價，為{UNADJUSTED_PRICE_ZH}。",
    )
    low: Decimal | None = Field(
        default=None,
        description=f"Lowest {UNADJUSTED_PRICE}.\n\n最低價，為{UNADJUSTED_PRICE_ZH}。",
    )
    close: Decimal | None = Field(
        default=None,
        description=(
            f"Closing {UNADJUSTED_PRICE}. HK closes are the exchange's official close and can "
            "lie outside high/low."
            f"\n\n收盤價，為{UNADJUSTED_PRICE_ZH}。港股收盤價為交易所的官方收盤價，"
            "可能落在最高價與最低價範圍之外。"
        ),
    )
    volume: int | None = Field(
        default=None,
        description=(
            "Shares traded for equities and ETFs. For indices it is the provider's figure "
            "and not comparable across indices."
            "\n\n股票與 ETF 為成交股數。指數則為供應商提供的數值，不同指數之間無法比較。"
        ),
    )
    total_ticks: int | None = Field(
        default=None,
        description=(
            "Number of trades, when the provider reports it.\n\n成交筆數（供應商有提供時）。"
        ),
    )
    turnover: Decimal | None = Field(
        default=None,
        description=(
            "Traded value in `currency`, when the provider reports it."
            "\n\n以 `currency` 計的成交金額（供應商有提供時）。"
        ),
    )
    source: str | None = Field(default=None, description=SOURCE)
    field_sources: dict[str, str] | None = Field(
        default=None,
        description=(
            "Fields whose value did not come from `source`, mapped to where it came from: "
            '`{"close": "hkex"}` after the exchange\'s official quote replaced it, `"manual"` '
            "after an operator correction. Null when every value is `source`'s own."
            "\n\n數值不是來自 `source` 的欄位，對應到其實際來源："
            '交易所官方報價取代後為 `{"close": "hkex"}`，操作人員修正後為 `"manual"`。'
            "所有數值都來自 `source` 時為 null。"
        ),
    )
    flags: list[EODFlag] | None = Field(
        default=None,
        description=EOD_FLAGS,
    )
    source_fetched_at: datetime | None = Field(default=None, description=SOURCE_FETCHED_AT)
    asof_ts: datetime = Field(description=ASOF_TS)
    created_at: datetime = Field(description=CREATED_AT)
    updated_at: datetime = Field(description=UPDATED_AT)

    model_config = ConfigDict(from_attributes=True)


class EODUnitsResponse(BaseModel):
    """How to read daily rows.

    如何解讀日 K 資料列。
    """

    price_adjustment: Literal["none"] = Field(
        default="none",
        description=(
            "Prices are as traded, not adjusted for splits or dividends."
            "\n\n價格為實際成交價，未經股票分割或股利還原。"
        ),
    )
    trade_date: Literal["exchange_local"] = Field(
        default="exchange_local",
        description=("`trade_date` is the exchange-local date.\n\n`trade_date` 為交易所當地日期。"),
    )
    instants: Literal["UTC"] = Field(
        default="UTC", description="Timestamps are UTC.\n\n時間戳記為 UTC。"
    )
    volume_by_asset_class: dict[str, VolumeUnit] = Field(
        description=(
            f"Unit of `volume` per asset class, e.g. `equity: share`. {VOLUME_UNIT}"
            f"\n\n各資產類別的 `volume` 單位，例如 `equity: share`。{VOLUME_UNIT_ZH}"
        )
    )


class EODListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    units: EODUnitsResponse = Field(
        description=("How to read prices, dates and volumes.\n\n如何解讀價格、日期與成交量。")
    )
    data: list[EODResponse] = Field(
        description=(
            "Daily bars ordered by trade date (see `order`), then by instrument_id."
            "\n\n日 K，依交易日排序（見 `order`），再依 instrument_id 排序。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


class InstrumentSummaryResponse(BaseModel):
    instrument_id: UUID = Field(description=INSTRUMENT_ID)
    symbol: str = Field(description=SYMBOL)
    name: str | None = Field(default=None, description="Instrument name.\n\n標的名稱。")
    market: str = Field(description=MARKET)
    asset_class: str = Field(
        description=(
            "Asset class, e.g. `equity`, `etf`, `index`."
            "\n\n資產類別，例如 `equity`、`etf`、`index`。"
        )
    )
    currency: str | None = Field(
        default=None, description="ISO 4217 quote currency.\n\nISO 4217 報價幣別。"
    )


class EODLatestQuote(BaseModel):
    input: str = Field(description="The value as the caller sent it.\n\n呼叫端送出的原始值。")
    instrument: InstrumentSummaryResponse = Field(description="The instrument.\n\n該標的。")
    trade_date: date = Field(
        description=(
            "Exchange-local date of the latest stored bar.\n\n已儲存最新一根 K 線的交易所當地日期。"
        )
    )
    open: Decimal | None = Field(
        default=None,
        description=f"Opening {UNADJUSTED_PRICE}.\n\n開盤價，為{UNADJUSTED_PRICE_ZH}。",
    )
    high: Decimal | None = Field(
        default=None,
        description=f"Highest {UNADJUSTED_PRICE}.\n\n最高價，為{UNADJUSTED_PRICE_ZH}。",
    )
    low: Decimal | None = Field(
        default=None,
        description=f"Lowest {UNADJUSTED_PRICE}.\n\n最低價，為{UNADJUSTED_PRICE_ZH}。",
    )
    close: Decimal | None = Field(
        default=None,
        description=f"Closing {UNADJUSTED_PRICE}.\n\n收盤價，為{UNADJUSTED_PRICE_ZH}。",
    )
    volume: int | None = Field(
        default=None, description="Volume; see `units`.\n\n成交量；見 `units`。"
    )
    turnover: Decimal | None = Field(
        default=None,
        description="Traded value in `currency`.\n\n以 `currency` 計的成交金額。",
    )
    previous_trade_date: date | None = Field(
        default=None,
        description=(
            "Date of the stored bar before `trade_date`; null if none."
            "\n\n`trade_date` 之前一根已儲存 K 線的日期；沒有時為 null。"
        ),
    )
    previous_close: Decimal | None = Field(
        default=None,
        description=("Close on `previous_trade_date`.\n\n`previous_trade_date` 的收盤價。"),
    )
    missing_sessions: int | None = Field(
        default=None,
        description=(
            "Open days of the market calendar strictly between `previous_trade_date` and "
            "`trade_date`. 0 means the previous bar is the prior session. Greater than 0 means "
            "bars are missing or the instrument was suspended; `change` and `change_percent` are "
            "then null because they would not be the latest session's move. Null when there is "
            "no previous bar or the market has no calendar."
            "\n\n市場交易日曆中，介於 `previous_trade_date` 與 `trade_date` 之間"
            "（不含兩端）的開市日數。0 表示前一根 K 線就是前一個交易日。"
            "大於 0 表示 K 線有缺漏或標的曾暫停交易；此時 `change` 與 `change_percent` "
            "為 null，因為它們不會是最新交易日的漲跌。"
            "沒有前一根 K 線或該市場沒有交易日曆時為 null。"
        ),
    )
    change: Decimal | None = Field(
        default=None,
        description=(
            "`close - previous_close`; null when either is missing or `missing_sessions` is not 0."
            "\n\n`close - previous_close`；任一值缺少或 `missing_sessions` 不為 0 時為 null。"
        ),
    )
    change_percent: Decimal | None = Field(
        default=None,
        description=(
            "`change / previous_close * 100`, 4 decimals; null whenever `change` is null."
            "\n\n`change / previous_close * 100`，取 4 位小數；`change` 為 null 時一律為 null。"
        ),
    )
    source: str | None = Field(default=None, description=SOURCE)
    field_sources: dict[str, str] | None = Field(
        default=None,
        description=(
            "Fields whose value did not come from `source`; see `list_eod`."
            "\n\n數值不是來自 `source` 的欄位；見 `list_eod`。"
        ),
    )
    flags: list[EODFlag] | None = Field(
        default=None,
        description=(
            "Open quality flags of this bar; see `list_eod`."
            "\n\n這根日線尚未解除的品質標記；見 `list_eod`。"
        ),
    )


class EODLatestMissing(BaseModel):
    input: str = Field(description="The value as the caller sent it.\n\n呼叫端送出的原始值。")
    reason: Literal["not_found", "ambiguous", "not_available", "no_data"] = Field(
        description=(
            "`not_found`: no such instrument. `ambiguous`: several asset classes share the "
            "symbol; resend one `instrument_id` from `matches`. `not_available`: FinDB serves "
            "no daily bars for it. `no_data`: no bar on or before `as_of_date`."
            "\n\n`not_found`：沒有此標的。`ambiguous`：多個資產類別共用此代號；"
            "請從 `matches` 選一個 `instrument_id` 重新送出。"
            "`not_available`：FinDB 未提供它的日 K。"
            "`no_data`：`as_of_date` 當日或之前沒有 K 線。"
        )
    )
    matches: list[InstrumentSummaryResponse] = Field(
        description=(
            "Candidates when `ambiguous`; otherwise empty."
            "\n\n`ambiguous` 時的候選標的；其他情況為空。"
        )
    )


class EODLatestResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    as_of_date: date | None = Field(
        default=None,
        description=(
            "Latest trade date considered; null means the latest stored."
            "\n\n納入考量的最新交易日；null 表示採用已儲存的最新資料。"
        ),
    )
    units: EODUnitsResponse = Field(
        description=("How to read prices, dates and volumes.\n\n如何解讀價格、日期與成交量。")
    )
    data: list[EODLatestQuote] = Field(
        description=(
            "One quote per found instrument, in order.\n\n每個找到的標的一筆報價，依序排列。"
        )
    )
    missing: list[EODLatestMissing] = Field(
        description=(
            "Inputs without a quote; they do not fail the request."
            "\n\n沒有報價的輸入；不會讓請求失敗。"
        )
    )


BIAS_RATIO_WINDOWS: tuple[int, ...] = (5, 10, 20, 60, 120, 240)


class BiasRatioValue(BaseModel):
    window: int = Field(
        description=(
            "Moving-average length in stored daily bars: 5 to 240."
            "\n\n移動平均的長度，以已儲存的日 K 根數計：5 到 240。"
        )
    )
    sma: Decimal | None = Field(
        default=None,
        description=(
            "Simple moving average of the last `window` closes up to and including "
            "`trade_date`, rounded to 4 decimal places; null when `reason` is set."
            "\n\n截至 `trade_date`（含）最近 `window` 個收盤價的簡單移動平均，"
            "四捨五入至小數點後 4 位；有 `reason` 時為 null。"
        ),
    )
    bias_percent: Decimal | None = Field(
        default=None,
        description=(
            "Bias ratio in percent: (close - sma) / sma * 100, from the unrounded "
            "average, rounded half up to 4 decimal places; null when `reason` is set."
            "\n\n乖離率（百分比）：(close - sma) / sma * 100，以未經捨入的平均值計算，"
            "再以四捨五入（half up）取至小數點後 4 位；有 `reason` 時為 null。"
        ),
    )
    missing_sessions: int | None = Field(
        default=None,
        description=(
            "Open days of the market calendar inside the window that have no stored bar. "
            "Null unless `reason` is `missing_sessions`."
            "\n\n區間內市場交易日曆的開市日中，沒有已儲存 K 線的天數。"
            "除非 `reason` 為 `missing_sessions`，否則為 null。"
        ),
    )
    reason: (
        Literal["insufficient_history", "missing_sessions", "missing_close", "calendar_unavailable"]
        | None
    ) = Field(
        default=None,
        description=(
            "Why the value is null. `insufficient_history`: fewer than `window` bars are stored. "
            "`missing_sessions`: the window skips open sessions (missing bars or a suspension), "
            "so it would not be a `window`-session average. `missing_close`: a bar in the window "
            "has no close. `calendar_unavailable`: the market calendar could not be read. "
            "Null when the value is reported."
            "\n\n數值為 null 的原因。`insufficient_history`：已儲存的 K 線少於 `window` 根。"
            "`missing_sessions`：區間內跳過了開市日（K 線缺漏或暫停交易），"
            "因此不會是 `window` 個交易日的平均。`missing_close`：區間內有 K 線沒有收盤價。"
            "`calendar_unavailable`：無法讀取市場交易日曆。有回報數值時為 null。"
        ),
    )


class BiasRatioResponse(BaseModel):
    instrument: InstrumentSummaryResponse = Field(description="The instrument.\n\n該標的。")
    trade_date: date = Field(description=TRADE_DATE)
    close: Decimal | None = Field(
        default=None,
        description=f"Closing {UNADJUSTED_PRICE}.\n\n收盤價，為{UNADJUSTED_PRICE_ZH}。",
    )
    values: list[BiasRatioValue] = Field(
        description=(
            "One entry per requested window, in ascending window order."
            "\n\n每個要求的區間一筆，依區間長度由小到大排列。"
        )
    )


class BiasRatioListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    price_basis: Literal["unadjusted_close"] = Field(
        default="unadjusted_close",
        description=(
            "Averages use stored closes as traded, not adjusted for dividends or splits, so a "
            "window that spans an ex-date mixes price levels."
            "\n\n平均值使用已儲存的實際成交收盤價，未經股利或股票分割還原，"
            "因此跨越除權息日的區間會混用不同的價格水準。"
        ),
    )
    windows: list[int] = Field(
        description="The windows computed for every row.\n\n每一列都會計算的區間。"
    )
    data: list[BiasRatioResponse] = Field(
        description=(
            "Rows ordered by trade date (see `order`), then by instrument_id."
            "\n\n資料列依交易日排序（見 `order`），再依 instrument_id 排序。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


class FuturesEODResponse(BaseModel):
    contract_id: UUID = Field(
        description="FinDB UUID of the expiry contract.\n\n該到期月份合約的 FinDB UUID。"
    )
    instrument_id: UUID = Field(
        description="FinDB UUID of the futures product.\n\n期貨商品的 FinDB UUID。"
    )
    product_code: str = Field(
        description=(
            "TAIFEX product: `TX`, `MTX`, `TMF`, `TE` or `TF`."
            "\n\n期交所商品：`TX`、`MTX`、`TMF`、`TE` 或 `TF`。"
        )
    )
    contract_code: str = Field(
        description=(
            "`<product_code>:<contract_month>`, e.g. `TX:202612` or `TX:202612W2`."
            "\n\n`<product_code>:<contract_month>`，例如 `TX:202612` 或 `TX:202612W2`。"
        )
    )
    contract_month: str | None = Field(
        default=None,
        description=(
            "TAIFEX expiry identifier: `YYYYMM` for monthly, `YYYYMMW1`-`W5` for weekly and "
            "`YYYYMMF1`-`F5` for Friday-weekly contracts."
            "\n\n期交所到期識別碼：月合約為 `YYYYMM`，週合約為 `YYYYMMW1`-`W5`，"
            "週五到期的週合約為 `YYYYMMF1`-`F5`。"
        ),
    )
    trade_date: date = Field(
        description=(
            "TAIFEX trade date. An `after_hours` session runs from the previous afternoon to "
            "05:00 Taipei and belongs to this date."
            "\n\n期交所交易日。`after_hours` 交易時段從前一天下午到台北時間 05:00，"
            "歸屬於此日期。"
        )
    )
    session: Literal["regular", "after_hours"] = Field(description="Trading session.\n\n交易時段。")
    open: Decimal | None = Field(
        default=None, description="Opening price; null if none.\n\n開盤價；沒有時為 null。"
    )
    high: Decimal | None = Field(
        default=None, description="Highest price; null if none.\n\n最高價；沒有時為 null。"
    )
    low: Decimal | None = Field(
        default=None, description="Lowest price; null if none.\n\n最低價；沒有時為 null。"
    )
    close: Decimal | None = Field(
        default=None,
        description="Last price; null if no trade.\n\n最後成交價；沒有成交時為 null。",
    )
    volume: int | None = Field(
        default=None,
        description="Contracts traded; 0 means no trade.\n\n成交口數；0 表示沒有成交。",
    )
    settlement_price: Decimal | None = Field(
        default=None,
        description=(
            "Daily settlement price; null when not published.\n\n每日結算價；未公布時為 null。"
        ),
    )
    open_interest: int | None = Field(
        default=None,
        description=(
            "Open contracts at session end; null when not published."
            "\n\n交易時段結束時的未平倉口數；未公布時為 null。"
        ),
    )
    source: str | None = Field(default=None, description=SOURCE)
    source_fetched_at: datetime | None = Field(default=None, description=SOURCE_FETCHED_AT)
    asof_ts: datetime = Field(description=ASOF_TS)
    created_at: datetime = Field(description=CREATED_AT)
    updated_at: datetime = Field(description=UPDATED_AT)


class FuturesUnitsResponse(BaseModel):
    """How to read futures rows.

    如何解讀期貨資料列。
    """

    price_adjustment: Literal["none"] = Field(
        default="none",
        description=(
            "Prices are as traded; there is no continuous series."
            "\n\n價格為實際成交價；沒有連續月序列。"
        ),
    )
    trade_date: Literal["exchange_local"] = Field(
        default="exchange_local",
        description="`trade_date` is the TAIFEX trade date.\n\n`trade_date` 為期交所交易日。",
    )
    instants: Literal["UTC"] = Field(
        default="UTC", description="Timestamps are UTC.\n\n時間戳記為 UTC。"
    )
    volume: Literal["contract"] = Field(
        default="contract",
        description="`volume` counts contracts traded.\n\n`volume` 為成交口數。",
    )
    open_interest: Literal["contract"] = Field(
        default="contract",
        description="`open_interest` counts open contracts.\n\n`open_interest` 為未平倉口數。",
    )


class FuturesEODListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    units: FuturesUnitsResponse = Field(
        description=("How to read prices, dates and volumes.\n\n如何解讀價格、日期與成交量。")
    )
    data: list[FuturesEODResponse] = Field(
        description=(
            "Contract quotes ordered by trade date (see `order`)."
            "\n\n合約行情，依交易日排序（見 `order`）。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


class FuturesContractResponse(BaseModel):
    contract_id: UUID = Field(
        description="FinDB UUID of the expiry contract.\n\n該到期月份合約的 FinDB UUID。"
    )
    instrument_id: UUID = Field(
        description="FinDB UUID of the futures product.\n\n期貨商品的 FinDB UUID。"
    )
    product_code: str = Field(description="TAIFEX product, e.g. `TX`.\n\n期交所商品，例如 `TX`。")
    contract_code: str = Field(
        description=(
            "`<product_code>:<contract_month>`; pass it to `list_futures_eod`."
            "\n\n`<product_code>:<contract_month>`；可傳給 `list_futures_eod`。"
        )
    )
    contract_month: str | None = Field(
        default=None,
        description=(
            "TAIFEX expiry identifier, e.g. `202612` or `202612W2`."
            "\n\n期交所到期識別碼，例如 `202612` 或 `202612W2`。"
        ),
    )
    contract_type: Literal["monthly", "weekly", "friday_weekly"] | None = Field(
        default=None,
        description=(
            "From `contract_month`: plain `YYYYMM`, a `W` suffix or an `F` suffix."
            "\n\n由 `contract_month` 判斷：單純 `YYYYMM`、帶 `W` 後綴或帶 `F` 後綴。"
        ),
    )
    first_trade_date: date = Field(
        description=("First trade date FinDB holds a quote for.\n\nFinDB 有行情的第一個交易日。")
    )
    last_trade_date: date = Field(
        description=(
            "Latest trade date FinDB holds a quote for; for a live contract this is the latest "
            "stored trading day. It is not an expiry date: FinDB records neither expiry nor "
            "final settlement dates."
            "\n\nFinDB 有行情的最新交易日；尚未到期的合約則為已儲存的最新交易日。這不是到期日："
            "FinDB 不記錄到期日，也不記錄最後結算日。"
        )
    )


class FuturesContractListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[FuturesContractResponse] = Field(
        description=(
            "Contracts, most recently quoted first, then by contract code."
            "\n\n合約，最近有行情者在前，再依合約代碼排序。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


class ExchangeQuoteResponse(BaseModel):
    instrument_id: UUID = Field(description=INSTRUMENT_ID)
    symbol: str = Field(description=SYMBOL)
    name: str | None = Field(default=None, description="Instrument name.\n\n標的名稱。")
    market: str = Field(description=MARKET)
    trade_date: date = Field(description=TRADE_DATE)
    board: str = Field(
        description=(
            "Exchange board, e.g. HKEX `main` or `gem`.\n\n交易所板別，例如 HKEX 的 `main` 或 `gem`。"
        )
    )
    currency: str = Field(
        description=("ISO 4217 currency of the trading counter.\n\n交易櫃台的 ISO 4217 幣別。")
    )
    trading_status: Literal["traded", "no_trade"] = Field(
        description=(
            "`traded` when volume is positive, `no_trade` when it is 0. Suspended securities "
            "are not in the report, so they have no row."
            "\n\n成交量大於 0 時為 `traded`，為 0 時為 `no_trade`。"
            "停牌證券不在報表中，因此沒有資料列。"
        )
    )
    previous_close: Decimal | None = Field(
        default=None,
        description=("Previous close as the exchange reports it.\n\n交易所公布的前一日收盤價。"),
    )
    close: Decimal | None = Field(
        default=None,
        description=(
            "Official close. Without a closing auction it is the median of last-minute "
            "nominal prices, not necessarily a trade, and can lie outside high/low."
            "\n\n官方收盤價。沒有收市競價時，為最後一分鐘名義價格（按盤價）的中位數，"
            "不一定是成交價，可能落在最高價與最低價範圍之外。"
        ),
    )
    high: Decimal | None = Field(
        default=None, description="Highest price; excludes odd lots.\n\n最高價；不含碎股。"
    )
    low: Decimal | None = Field(
        default=None, description="Lowest price; excludes odd lots.\n\n最低價；不含碎股。"
    )
    bid: Decimal | None = Field(
        default=None, description="Best bid at the close.\n\n收盤時的最佳買價。"
    )
    ask: Decimal | None = Field(
        default=None, description="Best ask at the close.\n\n收盤時的最佳賣價。"
    )
    volume: int = Field(description="Shares traded.\n\n成交股數。")
    turnover: Decimal = Field(
        description="Traded value in `currency`.\n\n以 `currency` 計的成交金額。"
    )
    source: str = Field(
        description=(
            "Exchange the report came from, e.g. `hkex`.\n\n報表來源的交易所，例如 `hkex`。"
        )
    )
    source_fetched_at: datetime = Field(description=SOURCE_FETCHED_AT)


class ExchangeQuoteListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[ExchangeQuoteResponse] = Field(
        description=(
            "Report rows ordered by trade date (see `order`), then by instrument."
            "\n\n報表資料列，依交易日排序（見 `order`），再依標的排序。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


class MinuteResponse(BaseModel):
    instrument_id: UUID = Field(description=INSTRUMENT_ID)
    symbol: str = Field(description=SYMBOL)
    name: str | None = Field(default=None, description="Instrument name.\n\n標的名稱。")
    market: str = Field(description=MARKET)
    trade_date: date = Field(description="Taiwan local trading date.\n\n台灣當地交易日。")
    bar_start_time: datetime = Field(
        description="UTC start of the minute.\n\n該分鐘的開始時間（UTC）。"
    )
    bar_end_time: datetime = Field(
        description="UTC end of the minute.\n\n該分鐘的結束時間（UTC）。"
    )
    signal_time: datetime = Field(
        description=(
            "UTC time the bar is final; equals bar_end_time."
            "\n\nK 線定案的時間（UTC）；等於 bar_end_time。"
        )
    )
    market_timezone: str = Field(description="Always `Asia/Taipei`.\n\n固定為 `Asia/Taipei`。")
    open: Decimal = Field(
        description=f"Opening {UNADJUSTED_PRICE}.\n\n開盤價，為{UNADJUSTED_PRICE_ZH}。"
    )
    high: Decimal = Field(
        description=f"Highest {UNADJUSTED_PRICE}.\n\n最高價，為{UNADJUSTED_PRICE_ZH}。"
    )
    low: Decimal = Field(
        description=f"Lowest {UNADJUSTED_PRICE}.\n\n最低價，為{UNADJUSTED_PRICE_ZH}。"
    )
    close: Decimal = Field(
        description=f"Closing {UNADJUSTED_PRICE}.\n\n收盤價，為{UNADJUSTED_PRICE_ZH}。"
    )
    volume: int | None = Field(
        default=None,
        description="Shares traded in the minute.\n\n該分鐘的成交股數。",
    )
    turnover: Decimal | None = Field(
        default=None, description="Traded value in TWD.\n\n以新台幣計的成交金額。"
    )
    trade_count: int | None = Field(
        default=None, description="Always null for this dataset.\n\n此資料集固定為 null。"
    )
    price_adjustment: str = Field(description="Always `none`.\n\n固定為 `none`。")
    source: str = Field(description=SOURCE)
    source_fetched_at: datetime = Field(description=SOURCE_FETCHED_AT)
    asof_ts: datetime = Field(description=ASOF_TS)
    created_at: datetime = Field(description=CREATED_AT)
    updated_at: datetime = Field(description=UPDATED_AT)

    model_config = ConfigDict(from_attributes=True)


class ResolvedDateRangeResponse(BaseModel):
    start_date: date | None = Field(
        default=None,
        description=(
            "First trade date the query covers (inclusive).\n\n查詢涵蓋的第一個交易日（含）。"
        ),
    )
    end_date: date | None = Field(
        default=None,
        description=(
            "Last trade date the query covers (inclusive).\n\n查詢涵蓋的最後一個交易日（含）。"
        ),
    )
    anchor: Literal["explicit", "latest_available"] = Field(
        description=(
            "`explicit` when the caller gave the dates; `latest_available` when FinDB chose "
            "them from the latest stored data."
            "\n\n呼叫端指定日期時為 `explicit`；"
            "由 FinDB 依已儲存的最新資料選定日期時為 `latest_available`。"
        )
    )


class MinuteListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[MinuteResponse] = Field(
        description="Minute bars, newest first.\n\n分 K，最新的在前。"
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)
    range: ResolvedDateRangeResponse = Field(
        description="Dates the query actually covers.\n\n查詢實際涵蓋的日期。"
    )


IntradayInterval = Literal["1m", "5m", "15m", "30m", "60m"]


class IntradayUnitsResponse(BaseModel):
    """How to read the rows; volumes are lots, unlike the share-based EOD.

    如何解讀資料列；成交量以張計，與以股計的 EOD 不同。
    """

    volume: Literal["lot"] = Field(
        default="lot",
        description=(
            "Volumes are lots (board lots of 1,000 shares), not shares."
            "\n\n成交量以張計（每張 1,000 股），不是股數。"
        ),
    )
    price_adjustment: Literal["none"] = Field(
        default="none",
        description="Prices are as traded, not adjusted.\n\n價格為實際成交價，未經還原。",
    )
    instants: Literal["UTC"] = Field(
        default="UTC", description="Timestamps are UTC.\n\n時間戳記為 UTC。"
    )
    trade_date: Literal["exchange_local"] = Field(
        default="exchange_local",
        description=("`trade_date` is the exchange-local date.\n\n`trade_date` 為交易所當地日期。"),
    )
    market_timezone: str = Field(
        description="IANA timezone of the exchange.\n\n交易所的 IANA 時區。"
    )


class IntradayBarResponse(BaseModel):
    trade_date: date = Field(description=TRADE_DATE)
    bar_start_time: datetime = Field(description="UTC start of the bar.\n\nK 線的開始時間（UTC）。")
    bar_end_time: datetime = Field(
        description=(
            "UTC end of the bar; aggregated bars are labelled by their end time."
            "\n\nK 線的結束時間（UTC）；彙總後的 K 線以結束時間標示。"
        )
    )
    session: str = Field(
        description=(
            "Trading session of the bar, e.g. `regular`.\n\nK 線所屬的交易時段，例如 `regular`。"
        )
    )
    open: Decimal = Field(
        description=f"Opening {UNADJUSTED_PRICE}.\n\n開盤價，為{UNADJUSTED_PRICE_ZH}。"
    )
    high: Decimal = Field(
        description=f"Highest {UNADJUSTED_PRICE}.\n\n最高價，為{UNADJUSTED_PRICE_ZH}。"
    )
    low: Decimal = Field(
        description=f"Lowest {UNADJUSTED_PRICE}.\n\n最低價，為{UNADJUSTED_PRICE_ZH}。"
    )
    close: Decimal = Field(
        description=f"Closing {UNADJUSTED_PRICE}.\n\n收盤價，為{UNADJUSTED_PRICE_ZH}。"
    )
    volume: int = Field(description="Lots traded in the bar.\n\n此 K 線的成交張數。")
    trade_count: int | None = Field(
        default=None,
        description=(
            "Trades in the bar; null if any minute lacks it."
            "\n\n此 K 線的成交筆數；任一分鐘缺少此值時為 null。"
        ),
    )
    vwap: Decimal | None = Field(
        default=None,
        description=(
            "Volume-weighted average price; null if any minute lacks it."
            "\n\n成交量加權平均價；任一分鐘缺少此值時為 null。"
        ),
    )
    source: str = Field(description=SOURCE)
    source_fetched_at: datetime = Field(description=SOURCE_FETCHED_AT)


class IntradayBarListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    instrument: InstrumentSummaryResponse = Field(
        description="The instrument queried.\n\n查詢的標的。"
    )
    dataset_key: str = Field(description="Dataset the rows come from.\n\n資料列所屬的資料集。")
    interval: IntradayInterval = Field(
        description="Bar interval of the rows.\n\n資料列的 K 線週期。"
    )
    units: IntradayUnitsResponse = Field(
        description=("How to read volumes, prices and times.\n\n如何解讀成交量、價格與時間。")
    )
    data: list[IntradayBarResponse] = Field(
        description=(
            "Bars, oldest first; minutes without trades have no bar."
            "\n\nK 線，最舊的在前；沒有成交的分鐘不產生 K 線。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)
    range: ResolvedDateRangeResponse = Field(
        description="Dates the query actually covers.\n\n查詢實際涵蓋的日期。"
    )


class IntradayTickResponse(BaseModel):
    trade_date: date = Field(description=TRADE_DATE)
    trade_time: datetime = Field(description="UTC time of the trade.\n\n成交時間（UTC）。")
    sequence: int = Field(
        description="Order of the trade within the day.\n\n此筆成交在當日的順序。"
    )
    session: str = Field(
        description="Trading session, e.g. `regular`.\n\n交易時段，例如 `regular`。"
    )
    price: Decimal = Field(
        description=f"Trade {UNADJUSTED_PRICE}.\n\n成交價，為{UNADJUSTED_PRICE_ZH}。"
    )
    volume: int = Field(description="Lots traded.\n\n成交張數。")
    tick_type: int | None = Field(
        default=None,
        description=(
            "Provider's trade-side flag, when given.\n\n供應商的成交方向旗標（有提供時）。"
        ),
    )
    bid_price: Decimal | None = Field(
        default=None, description="Best bid at the trade.\n\n成交當下的最佳買價。"
    )
    bid_volume: int | None = Field(
        default=None, description="Lots at the best bid.\n\n最佳買價的委買張數。"
    )
    ask_price: Decimal | None = Field(
        default=None, description="Best ask at the trade.\n\n成交當下的最佳賣價。"
    )
    ask_volume: int | None = Field(
        default=None, description="Lots at the best ask.\n\n最佳賣價的委賣張數。"
    )
    source: str = Field(description=SOURCE)
    source_fetched_at: datetime = Field(description=SOURCE_FETCHED_AT)


class IntradayTickListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    instrument: InstrumentSummaryResponse = Field(
        description="The instrument queried.\n\n查詢的標的。"
    )
    dataset_key: str = Field(description="Dataset the rows come from.\n\n資料列所屬的資料集。")
    units: IntradayUnitsResponse = Field(
        description=("How to read volumes, prices and times.\n\n如何解讀成交量、價格與時間。")
    )
    trade_date: date | None = Field(
        default=None,
        description=(
            "Trade date queried; null when nothing is stored."
            "\n\n查詢的交易日；沒有任何已儲存資料時為 null。"
        ),
    )
    anchor: Literal["explicit", "latest_available"] = Field(
        description=(
            "`latest_available` when FinDB picked the latest stored trade date."
            "\n\nFinDB 選用已儲存的最新交易日時為 `latest_available`。"
        )
    )
    data: list[IntradayTickResponse] = Field(
        description="Ticks in trade order.\n\n逐筆成交，依成交順序。"
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


class IntradayDownloadColumn(BaseModel):
    name: str = Field(description="Parquet column name.\n\nParquet 欄位名稱。")
    type: str = Field(description="Parquet column type.\n\nParquet 欄位型別。")
    nullable: bool = Field(description="Whether the column can be null.\n\n欄位是否可為 null。")
    description: str = Field(description="What the column holds.\n\n欄位內容說明。")


class IntradayDownloadLayout(BaseModel):
    """The columns every object in the manifest holds, as the contract publishes them.

    下載清單中每個物件包含的欄位，依契約發布的定義。
    """

    schema_id: Literal["intraday_partition"] = Field(
        default="intraday_partition",
        description="Contract the objects follow.\n\n物件遵循的契約。",
    )
    schema_version: int = Field(description="Contract version.\n\n契約版本。")
    record_kind: Literal["bar_1m", "tick"] = Field(
        description="Row type in the objects.\n\n物件中的資料列類型。"
    )
    format: Literal["parquet"] = Field(default="parquet", description="File format.\n\n檔案格式。")
    columns: list[IntradayDownloadColumn] = Field(
        description="Columns of every object.\n\n每個物件的欄位。"
    )


class IntradayDownloadDay(BaseModel):
    trade_date: date = Field(
        description="Trade date to take from the object.\n\n要從物件中取用的交易日。"
    )
    row_count: int = Field(description="Rows that date must have.\n\n該日期應有的資料列數。")


class IntradayDownloadObject(BaseModel):
    """One object to fetch, and the only trade dates to take from it.

    A month object can still hold rows of a day republished after the merge;
    those rows are superseded and that day is listed under its day object.

    一個要下載的物件，以及只應從中取用的交易日。

    月檔物件仍可能含有合併後才重新發布之日期的資料列；這些資料列已被取代，
    該日會列在它自己的日檔物件下。
    """

    url: str = Field(
        description=(
            "Presigned HTTPS URL; valid until `expires_at`."
            "\n\n預先簽署的 HTTPS URL；在 `expires_at` 之前有效。"
        )
    )
    object_layout: Literal["day", "month"] = Field(
        description=(
            "Whether the object holds one day or a merged month."
            "\n\n物件包含單日資料，或合併後的整月資料。"
        )
    )
    object_etag: str = Field(
        description=(
            "Expected ETag; a different ETag means the object was replaced."
            "\n\n預期的 ETag；ETag 不同表示物件已被替換。"
        )
    )
    trade_dates: list[IntradayDownloadDay] = Field(
        description=("The only trade dates to read from this object.\n\n只應從此物件讀取的交易日。")
    )


class IntradayDownloadQuota(BaseModel):
    usage_date: date = Field(description="UTC date the quota applies to.\n\n額度適用的 UTC 日期。")
    daily_limit: int = Field(
        description=(
            "Objects the key may receive per UTC day.\n\n此 key 每個 UTC 日可取得的物件數。"
        )
    )
    used: int = Field(
        description=(
            "Objects issued today, this manifest included.\n\n今日已發出的物件數，包含本次清單。"
        )
    )
    remaining: int = Field(description="Objects left today.\n\n今日剩餘的物件數。")


class IntradayDownloadManifestResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    instrument: InstrumentSummaryResponse = Field(
        description="The instrument queried.\n\n查詢的標的。"
    )
    dataset_key: str = Field(description="Dataset the objects belong to.\n\n物件所屬的資料集。")
    month: str = Field(description="Month covered, `YYYY-MM`.\n\n涵蓋的月份，格式 `YYYY-MM`。")
    units: IntradayUnitsResponse = Field(
        description=("How to read volumes, prices and times.\n\n如何解讀成交量、價格與時間。")
    )
    layout: IntradayDownloadLayout = Field(description="Columns of the objects.\n\n物件的欄位。")
    expires_at: datetime = Field(
        description="UTC time the URLs stop working.\n\nURL 失效的時間（UTC）。"
    )
    objects: list[IntradayDownloadObject] = Field(
        description="Objects to download.\n\n要下載的物件。"
    )
    quota: IntradayDownloadQuota = Field(
        description="The key's daily download quota.\n\n此 key 的每日下載額度。"
    )


class CalendarResponse(BaseModel):
    market: str = Field(
        description=(
            "Calendar market code, e.g. `TW`, `US`, `HK`, `TAIFEX`."
            "\n\n交易日曆的市場代碼，例如 `TW`、`US`、`HK`、`TAIFEX`。"
        )
    )
    trade_date: date = Field(description="Exchange-local date.\n\n交易所當地日期。")
    is_open: bool = Field(
        description=("Whether the market trades on this date.\n\n該市場在此日期是否開市交易。")
    )
    session_open: str | None = Field(
        default=None,
        description=(
            "Exchange-local opening time `HH:MM:SS`; null when closed."
            "\n\n交易所當地開盤時間 `HH:MM:SS`；休市時為 null。"
        ),
    )
    session_close: str | None = Field(
        default=None,
        description=(
            "Exchange-local closing time `HH:MM:SS`; null when closed."
            "\n\n交易所當地收盤時間 `HH:MM:SS`；休市時為 null。"
        ),
    )
    holiday_name: str | None = Field(
        default=None, description="Holiday name when closed.\n\n休市時的假日名稱。"
    )
    day_status: Literal["open", "closed", "settlement_only"] = Field(
        default="open",
        description=(
            "`settlement_only` means no trading but settlement still happens."
            "\n\n`settlement_only` 表示不交易，但仍進行交割。"
        ),
    )
    description: str | None = Field(
        default=None,
        description="Operator note for the date.\n\n操作人員對此日期的備註。",
    )
    calendar_source: Literal["published", "weekday_default"] = Field(
        default="published",
        description=(
            "`published` when an official calendar covers the date; `weekday_default` when "
            "FinDB assumed weekdays open and weekends closed."
            "\n\n官方交易日曆涵蓋此日期時為 `published`；"
            "FinDB 假設平日開市、週末休市時為 `weekday_default`。"
        ),
    )
    calendar_revision: int | None = Field(
        default=None,
        description=(
            "Revision of the published calendar; null when defaulted."
            "\n\n已發布交易日曆的修訂版本；採用預設時為 null。"
        ),
    )

    model_config = ConfigDict(from_attributes=True)


class CalendarListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[CalendarResponse] = Field(
        description="Calendar dates, oldest first.\n\n交易日曆日期，最舊的在前。"
    )
    pagination: PaginationInfo = Field(
        description="Page-number pagination with totals.\n\n含總數的頁碼分頁。"
    )


class PublishedCalendarYearResponse(BaseModel):
    market: str = Field(description="Calendar market code.\n\n交易日曆的市場代碼。")
    year: int = Field(description="Calendar year.\n\n日曆年度。")
    revision: int | None = Field(
        description=(
            "Published revision; null when fully defaulted."
            "\n\n已發布的修訂版本；全部採用預設時為 null。"
        )
    )
    status: Literal["published", "defaulted", "mixed"] = Field(
        description=(
            "Whether the days come from a published calendar, weekday defaults, or both."
            "\n\n這些日期來自已發布的交易日曆、平日預設，或兩者皆有。"
        )
    )
    coverage_complete: Literal[True] = Field(
        description="Always true: every date is listed.\n\n一律為 true：每個日期都會列出。"
    )
    timezone: str = Field(description="IANA timezone of the market.\n\n該市場的 IANA 時區。")
    expected_days: int = Field(description="Days in the year.\n\n該年度的天數。")
    actual_days: int = Field(description="Days listed.\n\n列出的天數。")
    days: list[CalendarResponse] = Field(
        description=("Every date of the year, oldest first.\n\n該年度的每個日期，最舊的在前。")
    )


class PublishedCalendarYearEnvelope(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: PublishedCalendarYearResponse = Field(description="The calendar year.\n\n該日曆年度。")


class MarketFreshnessSummaryResponse(BaseModel):
    market: str = Field(description=MARKET)
    slot_id: CanonicalSlotId = Field(
        description=("Daily update window the market belongs to.\n\n該市場所屬的每日更新時段。")
    )
    scheduled_local_time: time = Field(
        description="Local time the update is scheduled.\n\n排定更新的當地時間。"
    )
    timezone: str = Field(
        description=(
            "IANA timezone of `scheduled_local_time`.\n\n`scheduled_local_time` 的 IANA 時區。"
        )
    )
    status: Literal["not_due", "fresh", "partial", "late", "failed", "never_received"] = Field(
        description=(
            "`fresh`: the expected date is complete; `partial`: only part arrived; `late`: "
            "past due; `failed`: the update failed; `not_due`: nothing is expected yet; "
            "`never_received`: no data has ever arrived."
            "\n\n`fresh`：預期日期的資料已完整；`partial`：只收到部分；`late`：已逾期；"
            "`failed`：更新失敗；`not_due`：目前尚未預期有資料；"
            "`never_received`：從未收到任何資料。"
        )
    )
    expected_data_date: date | None = Field(
        default=None,
        description=("Trade date that should be available by now.\n\n此時應已可取得的交易日。"),
    )
    coverage_data_date: date | None = Field(
        default=None,
        description=("Latest trade date fully available.\n\n資料已完整可取得的最新交易日。"),
    )
    last_successful_update_at: datetime | None = Field(
        default=None,
        description=("UTC time of the last successful update.\n\n最近一次成功更新的時間（UTC）。"),
    )
    last_complete_at: datetime | None = Field(
        default=None,
        description=(
            "UTC time the market last became complete.\n\n該市場最近一次資料變為完整的時間（UTC）。"
        ),
    )
    next_scheduled_at: datetime = Field(
        description=("UTC time of the next scheduled update.\n\n下一次排定更新的時間（UTC）。")
    )
    feed_count: int = Field(description="Feeds that update this market.\n\n更新此市場的 feed 數。")
    fresh_feed_count: int = Field(description="Feeds that are fresh.\n\n資料新鮮的 feed 數。")
    late_feed_count: int = Field(
        description=(
            "Feeds that are late, partial or never received."
            "\n\n逾期、只收到部分或從未收到的 feed 數。"
        )
    )


class MarketFreshnessSummaryListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[MarketFreshnessSummaryResponse] = Field(
        description="One entry per market.\n\n每個市場一筆。"
    )


InstitutionalBoardValue = Literal["TWSE", "TPEX"]
BOARD = (
    "`TWSE` (listed market) or `TPEX` (over-the-counter market): the publishing exchange."
    "\n\n`TWSE`（上市）或 `TPEX`（上櫃）：發布資料的交易所。"
)


class InstitutionalFlowSides(BaseModel):
    buy: int | None = Field(
        default=None,
        description="Shares bought; null if not published.\n\n買進股數；未公布時為 null。",
    )
    sell: int | None = Field(
        default=None,
        description="Shares sold; null if not published.\n\n賣出股數；未公布時為 null。",
    )
    net: int | None = Field(
        default=None,
        description=(
            "Net shares (buy - sell); null if not published."
            "\n\n買賣超股數（buy - sell）；未公布時為 null。"
        ),
    )


class InstitutionalFlowResponse(BaseModel):
    trade_date: date = Field(description=TRADE_DATE)
    board: InstitutionalBoardValue = Field(description=BOARD)
    symbol: str = Field(
        description=(
            "Security code as the board lists it, warrants included, e.g. `2330`."
            "\n\n交易所列出的證券代號，包含權證，例如 `2330`。"
        )
    )
    name: str | None = Field(
        default=None,
        description="Security name as the board lists it.\n\n交易所列出的證券名稱。",
    )
    instrument: InstrumentSummaryResponse | None = Field(
        default=None,
        description="The FinDB TW equity or ETF instrument of this code; null for securities "
        "FinDB does not list, such as warrants."
        "\n\n此代號對應的 FinDB 台股股票或 ETF 標的；FinDB 未收錄的證券（例如權證）為 null。",
    )
    foreign_ex_dealer: InstitutionalFlowSides = Field(
        description=(
            "Foreign and mainland investors, excluding foreign dealers."
            "\n\n外資及陸資（不含外資自營商）。"
        )
    )
    foreign_dealer: InstitutionalFlowSides = Field(description="Foreign dealers.\n\n外資自營商。")
    foreign_total: InstitutionalFlowSides = Field(
        description=(
            "All foreign investors; TPEx prints it, TWSE does not (null sides)."
            "\n\n外資合計；TPEx 有列出，TWSE 沒有（各欄為 null）。"
        )
    )
    investment_trust: InstitutionalFlowSides = Field(
        description="Domestic investment trusts.\n\n投信。"
    )
    dealer_proprietary: InstitutionalFlowSides = Field(
        description=("Securities dealers trading on their own account.\n\n自營商（自行買賣）。")
    )
    dealer_hedge: InstitutionalFlowSides = Field(
        description="Securities dealers hedging.\n\n自營商（避險）。"
    )
    dealer_total: InstitutionalFlowSides = Field(
        description=(
            "All securities dealers; TWSE prints only the net.\n\n自營商合計；TWSE 只列出買賣超。"
        )
    )
    total_net: int = Field(
        description="Net shares of the three institutional investors as the board prints it: "
        "foreign excluding foreign dealers + investment trusts + dealers."
        "\n\n交易所列出的三大法人買賣超股數：外資（不含外資自營商） + 投信 + 自營商。"
    )
    source: str = Field(
        description=(
            "Publishing exchange's provider name: `twse` or `tpex`."
            "\n\n發布資料之交易所的供應商名稱：`twse` 或 `tpex`。"
        )
    )
    source_fetched_at: datetime = Field(
        description="When FinDB fetched this table (UTC).\n\nFinDB 抓取此表的時間（UTC）。"
    )


class InstitutionalFlowListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    unit: Literal["share"] = Field(
        default="share", description="Every value is in shares.\n\n所有數值皆以股計。"
    )
    data: list[InstitutionalFlowResponse] = Field(
        description=(
            "Rows ordered by trade date (see `order`), board and symbol, or by `sort`."
            "\n\n資料列依交易日（見 `order`）、交易所與代號排序，或依 `sort` 排序。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


FlowRankingSide = Literal["buy", "sell"]
FlowRankingInvestor = Literal["total", "foreign", "investment_trust", "dealer"]


class InstitutionalFlowRankedResponse(InstitutionalFlowResponse):
    rank: int = Field(
        description=(
            "Position in the ranking, 1 for the largest net buy (or sell), counted across pages."
            "\n\n在排行中的名次，1 為買超（或賣超）最多，跨頁連續計算。"
        )
    )
    net: int = Field(
        description=(
            "Net shares of the ranked `investor` (buy - sell); positive for a net buy, negative "
            "for a net sell."
            "\n\n排行所依 `investor` 的買賣超股數（buy - sell）；買超為正，賣超為負。"
        )
    )


class InstitutionalFlowRankingResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    unit: Literal["share"] = Field(
        default="share", description="Every value is in shares.\n\n所有數值皆以股計。"
    )
    trade_date: date = Field(description=TRADE_DATE)
    side: FlowRankingSide = Field(
        description="`buy`: net buys ranked; `sell`: net sells ranked.\n\n`buy`：買超排行；`sell`：賣超排行。"
    )
    investor: FlowRankingInvestor = Field(
        description="The investor whose net shares rank the rows.\n\n排行所依的法人別。"
    )
    data: list[InstitutionalFlowRankedResponse] = Field(
        description=(
            "Rows by `rank`; ties are ordered by board and symbol."
            "\n\n依 `rank` 排列的資料列；同值時依交易所與代號排序。"
        )
    )
    pagination: PaginationInfo = Field(
        description="Page-number pagination with totals.\n\n頁碼分頁，含總數。"
    )


class InstitutionalAmountResponse(BaseModel):
    buy_amount: int = Field(description="Amount bought in TWD.\n\n買進金額（新台幣）。")
    sell_amount: int = Field(description="Amount sold in TWD.\n\n賣出金額（新台幣）。")
    net_amount: int = Field(
        description="Net amount (buy - sell) in TWD.\n\n買賣超金額（buy - sell，新台幣）。"
    )
    reported: bool = Field(
        description="True when the board printed this line; false when FinDB added it from "
        "its parts (TWSE prints no foreign or dealer subtotal)."
        "\n\n交易所有列出此列時為 true；由 FinDB 加總其組成項目得出時為 false"
        "（TWSE 不列外資或自營商小計）。"
    )


class InstitutionalFlowSummaryResponse(BaseModel):
    trade_date: date = Field(description=TRADE_DATE)
    board: InstitutionalBoardValue = Field(description=BOARD)
    currency: Literal["TWD"] = Field(
        default="TWD", description="Currency of every amount.\n\n所有金額的幣別。"
    )
    foreign_ex_dealer: InstitutionalAmountResponse = Field(
        description=(
            "Foreign and mainland investors, excluding foreign dealers."
            "\n\n外資及陸資（不含外資自營商）。"
        )
    )
    foreign_dealer: InstitutionalAmountResponse = Field(
        description="Foreign dealers.\n\n外資自營商。"
    )
    foreign_total: InstitutionalAmountResponse = Field(
        description="All foreign investors.\n\n外資合計。"
    )
    investment_trust: InstitutionalAmountResponse = Field(
        description="Domestic investment trusts.\n\n投信。"
    )
    dealer_proprietary: InstitutionalAmountResponse = Field(
        description=("Securities dealers trading on their own account.\n\n自營商（自行買賣）。")
    )
    dealer_hedge: InstitutionalAmountResponse = Field(
        description="Securities dealers hedging.\n\n自營商（避險）。"
    )
    dealer_total: InstitutionalAmountResponse = Field(
        description="All securities dealers.\n\n自營商合計。"
    )
    total: InstitutionalAmountResponse = Field(
        description="The three institutional investors as the board prints it. Foreign dealers "
        "are excluded: their trades are already counted under dealers."
        "\n\n交易所列出的三大法人合計。不含外資自營商：其交易已計入自營商。"
    )
    source: str = Field(
        description=(
            "Publishing exchange's provider name: `twse` or `tpex`."
            "\n\n發布資料之交易所的供應商名稱：`twse` 或 `tpex`。"
        )
    )
    source_fetched_at: datetime = Field(
        description="When FinDB fetched this table (UTC).\n\nFinDB 抓取此表的時間（UTC）。"
    )


class InstitutionalFlowSummaryListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[InstitutionalFlowSummaryResponse] = Field(
        description=(
            "One row per board and trade date, ordered by trade date (see `order`)."
            "\n\n每個交易所每個交易日一列，依交易日排序（見 `order`）。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


# --- Hang Seng indexes (HSIL reference documents) -------------------------------------

INDEX_CODE = (
    "HSIL index code, e.g. `00001.00` (HSI) or `00011.08` (HSCI Financials)."
    "\n\nHSIL 指數代碼，例如 `00001.00`（HSI）或 `00011.08`（HSCI 金融業）。"
)
DERIVED = (
    "True when the date is before the series' first stored constituent report: the list is "
    "then rolled back from HSIL's published changes and may differ from what HSIL listed "
    "(temporary trading counters are not in the change workbooks)."
    "\n\n日期早於該系列第一份已儲存的成分股報告時為 true：此時名單是由 HSIL 公布的變動"
    "回推而得，可能與 HSIL 當時列出的不同（臨時交易櫃台不在變動檔中）。"
)


class IndexClassificationResponse(BaseModel):
    scheme: Literal["hsics"] = Field(
        description="Hang Seng Industry Classification System.\n\n恒生行業分類系統。"
    )
    code: str = Field(
        description=(
            "HSICS industry code, e.g. `50` (Financials).\n\nHSICS 行業代碼，例如 `50`（金融業）。"
        )
    )
    name_en: str = Field(description="Industry name in English.\n\n行業英文名稱。")
    name_zh: str | None = Field(
        default=None, description="Industry name in Chinese.\n\n行業中文名稱。"
    )


class IndexDefinitionResponse(BaseModel):
    code: str = Field(description=INDEX_CODE)
    name_en: str = Field(
        description="Index name in English, as HSIL names it.\n\nHSIL 使用的指數英文名稱。"
    )
    name_zh: str | None = Field(
        default=None, description="Index name in Chinese.\n\n指數中文名稱。"
    )
    series: Literal["hsi", "hsci"] = Field(
        description="`hsi`: Hang Seng Index and its four sub-indexes; `hsci`: Hang Seng "
        "Composite Index and its twelve HSICS industry indexes."
        "\n\n`hsi`：恒生指數及其四個分類指數；`hsci`：恒生綜合指數及其十二個 HSICS 行業指數。"
    )
    parent_code: str | None = Field(
        default=None,
        description=(
            "The series index a sub-index or industry index belongs to."
            "\n\n分類指數或行業指數所屬的系列指數。"
        ),
    )
    classification: IndexClassificationResponse | None = Field(
        default=None,
        description=(
            "The HSICS industry an industry index stands for.\n\n行業指數所代表的 HSICS 行業。"
        ),
    )
    history_start: date | None = Field(
        default=None,
        description=(
            "Earliest effective date HSIL lists for this index; nothing earlier is served."
            "\n\nHSIL 為此指數列出的最早生效日期；更早的資料不提供。"
        ),
    )
    observed_from: date | None = Field(
        default=None,
        description=(
            "First stored constituent report of the series.\n\n該系列第一份已儲存的成分股報告。"
        ),
    )
    latest_report_date: date | None = Field(
        default=None,
        description=(
            "Latest stored constituent report of this index.\n\n此指數最新一份已儲存的成分股報告。"
        ),
    )
    constituent_count: int = Field(
        description="Current number of constituents.\n\n目前的成分股數量。"
    )


class IndexListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[IndexDefinitionResponse] = Field(
        description="Every stored index, by code.\n\n所有已儲存的指數，依代碼排序。"
    )


class IndexConstituentResponse(BaseModel):
    symbol: str = Field(
        description=(
            "HKEX 5-digit stock code, e.g. `00005`.\n\nHKEX 5 位數股票代號，例如 `00005`。"
        )
    )
    name_en: str | None = Field(
        default=None, description="Short name as HSIL lists it.\n\nHSIL 列出的簡稱。"
    )
    instrument: InstrumentSummaryResponse | None = Field(
        default=None,
        description=(
            "The FinDB instrument of this code over the membership, when known."
            "\n\n成分期間此代號對應的 FinDB 標的（已知時）。"
        ),
    )
    member_since: date | None = Field(
        default=None,
        description="Effective date the symbol joined; null when it joined before HSIL's "
        "earliest recorded change."
        "\n\n此代號加入的生效日期；在 HSIL 最早記錄的變動之前即已加入時為 null。",
    )
    weight_pct: Decimal | None = Field(
        default=None,
        description=(
            "Weight in the index (%) in the report of `weights_date`."
            "\n\n`weights_date` 報告中的指數權重（%）。"
        ),
    )
    close: Decimal | None = Field(
        default=None,
        description=(
            "Closing price in the report of `weights_date`.\n\n`weights_date` 報告中的收盤價。"
        ),
    )


class IndexConstituentListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    index: IndexDefinitionResponse = Field(description="The index.\n\n該指數。")
    as_of: date = Field(
        description="Exchange-local date the list is for.\n\n名單適用的交易所當地日期。"
    )
    derived: bool = Field(description=DERIVED)
    weights_date: date | None = Field(
        default=None,
        description="The latest stored report on or before `as_of` that weights come from; "
        "null when there is none."
        "\n\n權重所依據、`as_of` 當日或之前最新一份已儲存的報告；沒有時為 null。",
    )
    data: list[IndexConstituentResponse] = Field(
        description="Constituents, by symbol.\n\n成分股，依代號排序。"
    )


class IndexChangeResponse(BaseModel):
    effective_date: date = Field(
        description=("Exchange-local date the change took effect.\n\n變動生效的交易所當地日期。")
    )
    action: Literal["add", "delete"] = Field(description="Addition or deletion.\n\n加入或刪除。")
    symbol: str = Field(description="HKEX 5-digit stock code.\n\nHKEX 5 位數股票代號。")
    name_en: str | None = Field(
        default=None, description="Short name as HSIL lists it.\n\nHSIL 列出的簡稱。"
    )
    name_zh: str | None = Field(default=None, description="Chinese short name.\n\n中文簡稱。")
    constituents_after: int = Field(
        description=(
            "Number of constituents once every change of that date is applied."
            "\n\n套用該日期所有變動後的成分股數量。"
        )
    )


class IndexChangeListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    index: IndexDefinitionResponse = Field(description="The index.\n\n該指數。")
    data: list[IndexChangeResponse] = Field(
        description=(
            "Effective changes, newest first, in HSIL's order within a date."
            "\n\n已生效的變動，最新的在前；同一日期內依 HSIL 的順序。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)


class HsicsClassificationResponse(BaseModel):
    symbol: str = Field(description="HKEX 5-digit stock code.\n\nHKEX 5 位數股票代號。")
    name_en: str | None = Field(
        default=None, description="Short name as HSIL lists it.\n\nHSIL 列出的簡稱。"
    )
    instrument: InstrumentSummaryResponse | None = Field(
        default=None,
        description=(
            "The FinDB instrument of this code, when known.\n\n此代號對應的 FinDB 標的（已知時）。"
        ),
    )
    industry: IndexClassificationResponse = Field(description="The HSICS industry.\n\nHSICS 行業。")
    index_code: str = Field(
        description=(
            "The HSCI industry index the symbol is a member of.\n\n此代號所屬的 HSCI 行業指數。"
        )
    )
    member_since: date | None = Field(
        default=None,
        description="Effective date it joined that industry index; null when before HSIL's "
        "earliest recorded change."
        "\n\n加入該行業指數的生效日期；早於 HSIL 最早記錄的變動時為 null。",
    )


class HsicsClassificationListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    as_of: date = Field(
        description=("Exchange-local date of the classification.\n\n分類所依據的交易所當地日期。")
    )
    derived: bool = Field(description=DERIVED)
    data: list[HsicsClassificationResponse] = Field(
        description=(
            "HSCI constituents with their industry, by symbol.\n\nHSCI 成分股及其行業，依代號排序。"
        )
    )


class PanelFieldResponse(BaseModel):
    """One value column of a panel table.

    面板表的一個數值欄位。
    """

    field: str = Field(
        description=(
            "Field name; a key of each row's `values`.\n\n欄位名稱；每一列 `values` 裡的鍵。"
        )
    )
    type: Literal["int64", "double", "string", "bool", "date32[day]", "timestamp[us, tz=UTC]"] = (
        Field(description="Value type.\n\n值的型別。")
    )
    unit: str = Field(
        description=(
            "Unit of the value: `lot` (1,000 shares), `share`, `twd`, `quote_currency` (the "
            "security's trading currency: renminbi for codes ending in K, otherwise New Taiwan "
            "dollars), `thousand_twd` (NT$1,000), `percent`, `ratio`, `count`, `contract` (futures contracts), `point` "
            "(index points), `minute`, `year`, `text`, `flag`, `date` (a calendar date, "
            "`YYYY-MM-DD`), `time` (an instant in UTC) or `by_label` (named by each row's "
            "series label)."
            "\n\n值的單位：`lot`（張，1,000 股）、`share`（股）、`twd`（新台幣元）、`quote_currency`"
            "（該證券的交易幣別：代號以 K 結尾為人民幣，其餘為新台幣）、`thousand_twd`（新台幣千元）、`percent`（%）、`ratio`（倍數）、`count`（筆數）、`contract`（期貨口數）、"
            "`point`（指數點數）、`minute`（分鐘）、`year`（年）、`text`（文字）、`flag`（旗標）、"
            "`date`（日期，`YYYY-MM-DD`）、`time`（UTC 時間點）或 `by_label`（由各列的序列名稱標明）。"
        )
    )
    description_en: str = Field(
        description="What the field means, in English.\n\n欄位意義的英文說明。"
    )
    description_zh: str = Field(
        description=("What the field means, in Traditional Chinese.\n\n欄位意義的繁體中文說明。")
    )


class PanelCoverageResponse(BaseModel):
    """Dates a panel table holds.

    面板表已儲存的日期範圍。
    """

    first_date: date = Field(description="Earliest stored data date.\n\n最早的已儲存資料日。")
    latest_date: date = Field(description="Latest stored data date.\n\n最新的已儲存資料日。")
    dates: int = Field(
        description=(
            "Stored data dates, including dates published without rows."
            "\n\n已儲存的資料日數，包含已發布但沒有資料列的日期。"
        )
    )


class PanelTableResponse(BaseModel):
    """A daily panel table: one row per security (or named series) and data date.

    每日面板表：每個證券（或具名序列）每個資料日一列。
    """

    table: str = Field(
        description=(
            "Table name; pass it to `list_panel_rows`.\n\n表名；查詢 `list_panel_rows` 時帶入。"
        )
    )
    dataset_key: str = Field(description="Dataset the table belongs to.\n\n表所屬的資料集。")
    name_en: str = Field(description="English name of the table.\n\n表的英文名稱。")
    name_zh: str = Field(description="Traditional Chinese name of the table.\n\n表的繁體中文名稱。")
    column_kind: Literal["security", "series"] = Field(
        description=(
            "`security`: each row's `symbol` is a security code. `series`: it is the name of a "
            "market-level series."
            "\n\n`security`：每一列的 `symbol` 是證券代號。`series`：是市場層級序列的名稱。"
        )
    )
    fields: list[PanelFieldResponse] = Field(
        description="Value fields of the table, in order.\n\n表的數值欄位，依序排列。"
    )
    coverage: PanelCoverageResponse | None = Field(
        default=None,
        description=(
            "Stored dates; null while the table has no data yet."
            "\n\n已儲存的日期；尚無資料時為 null。"
        ),
    )


class PanelTableListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[PanelTableResponse] = Field(
        description="Panel tables that can be queried.\n\n可查詢的面板表。"
    )


class PanelRowResponse(BaseModel):
    data_date: date = Field(
        description=("Exchange-local date the values are for.\n\n這些值所屬的交易所當地日期。")
    )
    symbol: str = Field(
        description=(
            "Security code, or the series name for a `series` table."
            "\n\n證券代號；`series` 型的表則是序列名稱。"
        )
    )
    source_label: str = Field(
        description=(
            "The provider's own label for this security or series."
            "\n\n來源對這個證券或序列的原始標示。"
        )
    )
    instrument_id: UUID | None = Field(
        default=None,
        description=(
            "The FinDB instrument with this symbol, when exactly one TW equity or ETF has it; "
            "null for warrants, emerging-board stocks, series and ambiguous symbols."
            "\n\n此代號對應的 FinDB 標的（恰有一檔台股股票或 ETF 時）；權證、興櫃、序列與"
            "有歧義的代號為 null。"
        ),
    )
    values: dict[str, int | float | str | bool | datetime | date | None] = Field(
        description=(
            "Field name to value, in the units given by `units`; null where the provider "
            "published no value."
            "\n\n欄位名稱對應的值，單位見 `units`；來源沒有發布值時為 null。"
        )
    )
    source: str = Field(description=SOURCE)
    source_fetched_at: datetime = Field(description=SOURCE_FETCHED_AT)


class PanelRowListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    table: PanelTableResponse = Field(description="The table queried.\n\n查詢的表。")
    units: dict[str, str] = Field(
        description=(
            "Unit of each returned field; quantities are in the provider's own unit, so check "
            "it before combining tables (lots here, shares there)."
            "\n\n每個回傳欄位的單位；數量維持來源的單位，跨表合併前請先確認（有的是張、有的是股）。"
        )
    )
    data: list[PanelRowResponse] = Field(
        description=(
            "Rows: oldest first for one symbol, by symbol for one date."
            "\n\n資料列：查單一代號時最舊在前，查單一日期時依代號排序。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)
    range: ResolvedDateRangeResponse = Field(
        description="Dates the query actually covers.\n\n查詢實際涵蓋的日期。"
    )


CorporateActionTypeValue = Literal["split", "cash_dividend", "special_cash_dividend"]
CorporateActionSubtypeValue = Literal[
    "forward_split",
    "reverse_split",
    "stock_dividend",
    "bonus_issue",
    "spin_off",
    "rights_issue",
    "adr_ratio_change",
    "unknown",
]


class CorporateActionResponse(BaseModel):
    action_id: UUID = Field(description="FinDB event identifier.\n\nFinDB 的事件識別碼。")
    instrument: InstrumentSummaryResponse = Field(
        description="The US equity the event belongs to.\n\n事件所屬的美股個股。"
    )
    action_type: CorporateActionTypeValue = Field(
        description=(
            "`split` (every share-count change: splits, reverse splits, stock dividends and "
            "the like), `cash_dividend` or `special_cash_dividend`. One instrument has at most "
            "one event of each type on an ex-date."
            "\n\n`split`（所有改變股數的事件：分割、合併、股票股利等）、`cash_dividend` 或 "
            "`special_cash_dividend`。同一標的在同一除權息日每種類型最多一筆。"
        )
    )
    action_subtype: CorporateActionSubtypeValue | None = Field(
        default=None,
        description=(
            "Kind of share-count change for a `split`: `forward_split`, `reverse_split`, "
            "`stock_dividend`, `bonus_issue`, `spin_off`, `rights_issue`, `adr_ratio_change` "
            "or `unknown`; null for dividends. The provider may revise it."
            "\n\n`split` 的細分：`forward_split`、`reverse_split`、`stock_dividend`、"
            "`bonus_issue`、`spin_off`、`rights_issue`、`adr_ratio_change` 或 `unknown`；"
            "股息為 null。來源可能修改。"
        ),
    )
    ex_date: date = Field(
        description=(
            "Ex-date in New York (YYYY-MM-DD): the first trading day the price reflects the "
            "event.\n\n除權息日（紐約日期，YYYY-MM-DD）：價格開始反映事件的第一個交易日。"
        )
    )
    record_date: date | None = Field(default=None, description="Record date.\n\n登記日。")
    pay_date: date | None = Field(default=None, description="Payment date.\n\n發放日。")
    declaration_date: date | None = Field(default=None, description="Declaration date.\n\n宣告日。")
    split_numerator: int | None = Field(
        default=None,
        description=(
            "Shares after the change, per `split_denominator` shares before: 10 and 1 for a "
            "10-for-1 split, 1 and 20 for a 1-for-20 reverse split; null for dividends."
            "\n\n每 `split_denominator` 股變動後的股數：一拆十為 10 與 1，二十併一為 1 與 20；"
            "股息為 null。"
        ),
    )
    split_denominator: int | None = Field(
        default=None,
        description="Shares before the change; null for dividends.\n\n變動前的股數；股息為 null。",
    )
    ratio: Decimal | None = Field(
        default=None,
        description=(
            "`split_numerator` / `split_denominator` to 8 decimals: 10 for a 10-for-1 split, "
            "0.05 for a 1-for-20 reverse split; null for dividends."
            "\n\n`split_numerator` / `split_denominator`，取到小數 8 位：一拆十為 10，"
            "二十併一為 0.05；股息為 null。"
        ),
    )
    cash_amount: Decimal | None = Field(
        default=None,
        description=(
            "Cash paid per share as announced, not adjusted for later splits; null for splits. "
            "An ADR's amount is the provider's US dollar conversion and is revised more often."
            "\n\n公告當時的每股現金金額，沒有依之後的分割調整；分割為 null。ADR 的金額是來源"
            "換算的美元金額，修改較多。"
        ),
    )
    currency: str | None = Field(
        default=None, description="Currency of `cash_amount`.\n\n`cash_amount` 的幣別。"
    )
    frequency: str | None = Field(
        default=None,
        description=(
            "Dividend frequency as the provider labels it, e.g. `Quarterly`, `Special`; null "
            "for splits.\n\n來源標示的股息頻率，例如 `Quarterly`、`Special`；分割為 null。"
        ),
    )
    source: str = Field(description="Provider name, e.g. `fmp`.\n\n供應商名稱，例如 `fmp`。")
    first_seen_at: datetime | None = Field(
        default=None,
        description=(
            "When FinDB first received the event (UTC); later revisions keep it."
            "\n\nFinDB 第一次收到這筆事件的時間（UTC）；之後的修改不會改變它。"
        ),
    )
    asof_ts: datetime = Field(
        description=(
            "When the provider's fetch that wrote these values was taken (UTC)."
            "\n\n寫入目前數值的那次抓取時間（UTC）。"
        )
    )
    withdrawn_at: datetime | None = Field(
        default=None,
        description=(
            "When the event disappeared from the provider's calendar (UTC); null while it is "
            "listed. Withdrawn events are returned only with `include_withdrawn=true`."
            "\n\n事件從來源行事曆消失的時間（UTC）；仍在行事曆中為 null。只有 "
            "`include_withdrawn=true` 時才回傳已消失的事件。"
        ),
    )


class CorporateActionListResponse(BaseModel):
    success: Literal[True] = Field(default=True, description=SUCCESS)
    data: list[CorporateActionResponse] = Field(
        description=(
            "Events ordered by ex-date (see `order`), symbol and type."
            "\n\n事件依除權息日（見 `order`）、代號與類型排序。"
        )
    )
    pagination: CursorPaginationInfo = Field(description=CURSOR_PAGINATION)
