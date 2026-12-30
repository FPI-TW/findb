"""``panel_table.v1``: one panel table's recent dates delivered as a stored object."""

from __future__ import annotations

import copy
from uuid import UUID

import pytest
from httpx import AsyncClient
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import get_settings
from app.models.canonical import PanelPartition
from app.models.raw import RawMarketPayload
from app.models.registry import DatasetRegistry, IngestionAttempt, IngestionRun
from app.panel_dictionary import LEADING_COLUMNS, load_panel_dictionary, parse_panel_dictionary
from app.schemas.full_market import UniverseMemberInput
from app.schemas.ingress import PanelTableIngressRequest
from app.services import ingress_contracts
from app.services.ingress_contracts import (
    get_contract_json_schema,
    panel_table_refusal,
    validate_ingress_request,
)
from app.services.source_clients import create_source_client

ACCOUNT = "a" * 32
DIGEST = "b" * 64
ROWS_DIGEST = "c" * 64
PREFIX = f"r2://{ACCOUNT}/findb-test-raw/finlab/tw_market_panel_late/0123456789abcdef"
REF = f"{PREFIX}/{DIGEST}.json"
ROWS_REF = f"{PREFIX}/{ROWS_DIGEST}.rows.parquet"
DATASET = "tw_market_panel_late"
TABLE = "margin_transactions"
MAPPING = load_panel_dictionary().table(TABLE).mapping_sha256()


def _request(**table) -> dict:
    return {
        "dataset_key": DATASET,
        "schema_id": "panel_table",
        "schema_version": 1,
        "source": "finlab",
        "request_key": f"finlab:{DATASET}:{TABLE}:2026-12-08",
        "idempotency_key": f"finlab:{DATASET}:{TABLE}:2026-12-08:{ROWS_DIGEST[:16]}",
        "fetched_at": "2026-12-08T14:10:00Z",
        "payload": {
            "batch": {
                "data_date": "2026-12-08",
                "delivery_mode": "incremental",
                "declared_record_count": 1,
                "source_raw_ref": REF,
                "source_raw_sha256": DIGEST,
            },
            "data": [
                {
                    "symbol": TABLE,
                    "source_symbol": TABLE,
                    "trade_date": "2026-12-08",
                    "mapping_sha256": MAPPING,
                    "days": [
                        {"data_date": "2026-12-04", "row_count": 2240},
                        {"data_date": "2026-12-07", "row_count": 2241},
                        {"data_date": "2026-12-08", "row_count": 2243},
                    ],
                    "row_count": 6724,
                    "rows_ref": ROWS_REF,
                    "rows_sha256": ROWS_DIGEST,
                    "rows_bytes": 1_534_000,
                    "rows_format": "parquet",
                    "source_published_at": "2026-12-08T13:29:00Z",
                    **table,
                }
            ],
        },
    }


def _changed(path: str, value) -> dict:
    """The valid request with one value replaced; ``...`` removes the field."""
    request = _request()
    target = request
    *parents, leaf = path.split(".")
    for name in parents:
        target = target[int(name)] if name.isdigit() else target[name]
    if value is ...:
        del target[leaf]
    else:
        target[leaf] = value
    return request


def _dataset_config() -> dict:
    return {
        "schema_id": "panel_table",
        "accepted_schema_versions": [1],
        "current_schema_version": 1,
        "schema_enforcement": "enforce",
        "allowed_sources": ["finlab"],
        "defaults": {"market": "TW", "asset_class": "equity"},
    }


def _published_schema_errors(request: dict) -> list:
    """What a producer sees: the published artifact, as the Fetcher validates it."""
    validator = Draft202012Validator(
        get_contract_json_schema("panel_table", 1), format_checker=FormatChecker()
    )
    return list(validator.iter_errors(request))


def test_a_table_is_described_by_reference_and_carries_no_rows() -> None:
    request = validate_ingress_request(_request())

    assert isinstance(request, PanelTableIngressRequest)
    assert request.payload.batch.source_raw_ref == REF
    (table,) = request.payload.data
    assert (table.symbol, table.row_count, len(table.days)) == (TABLE, 6724, 3)
    assert (table.rows_ref, table.rows_sha256) == (ROWS_REF, ROWS_DIGEST)
    assert table.source_published_at.isoformat() == "2026-12-08T13:29:00+00:00"
    assert _published_schema_errors(_request()) == []


def test_a_date_published_without_rows_is_listed_with_a_zero_count() -> None:
    days = [
        {"data_date": "2026-12-07", "row_count": 3},
        {"data_date": "2026-12-08", "row_count": 0},
    ]

    table = validate_ingress_request(_request(days=days, row_count=3)).payload.data[0]

    assert [day.row_count for day in table.days] == [3, 0]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        # The provider files and the mapped rows are both mandatory, checksummed,
        # credential-free and inside a plain R2 path.
        ("payload.batch.source_raw_ref", ...),
        ("payload.batch.source_raw_sha256", ...),
        ("payload.batch.source_raw_sha256", "B" * 64),
        ("payload.batch.source_raw_ref", REF.replace("r2://", "https://")),
        ("payload.data.0.rows_ref", ...),
        ("payload.data.0.rows_sha256", ...),
        ("payload.data.0.rows_ref", ROWS_REF.replace(ACCOUNT, f"key:secret@{ACCOUNT}")),
        ("payload.data.0.rows_ref", ROWS_REF + "?versionId=1"),
        ("payload.data.0.rows_ref", ROWS_REF.replace("/finlab/", "/finlab/../")),
        # One table as of one date: never a full snapshot, a sequence or a row list.
        ("payload.batch.delivery_mode", "full_snapshot"),
        ("payload.batch.declared_record_count", 3),
        ("payload.batch.sequence", 1),
        ("payload.data", []),
        ("payload.data.0.margin_buy", 12),
        # The table becomes one segment of the canonical object key.
        ("payload.data.0.symbol", "margin/../price"),
        ("payload.data.0.symbol", "Margin_Transactions"),
        ("payload.data.0.mapping_sha256", ...),
        ("payload.data.0.mapping_sha256", "D" * 64),
        # JSON true is not a count, in the model as in the published schema.
        ("payload.batch.declared_record_count", True),
        ("payload.data.0.row_count", True),
        ("payload.data.0.rows_bytes", True),
        ("payload.data.0.days.0.row_count", True),
        ("payload.data.0.days", []),
        ("payload.data.0.days.0.row_count", -1),
        ("payload.data.0.rows_bytes", 0),
        ("payload.data.0.rows_bytes", 16 * 1024 * 1024 + 1),
        ("payload.data.0.rows_format", "json"),
        ("payload.data.0.source_published_at", ...),
    ],
)
def test_the_model_and_the_published_schema_refuse_the_same_shapes(path, value) -> None:
    request = _changed(path, value)

    with pytest.raises(ValidationError):
        validate_ingress_request(request)
    assert _published_schema_errors(request)


def test_two_tables_cannot_share_a_request() -> None:
    request = _request()
    request["payload"]["data"].append(copy.deepcopy(request["payload"]["data"][0]))
    request["payload"]["batch"]["declared_record_count"] = 2

    with pytest.raises(ValidationError):
        validate_ingress_request(request)
    assert _published_schema_errors(request)


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        ("payload.data.0.trade_date", "2026-12-07", "trade_date must equal batch data_date"),
        ("payload.data.0.days.0.data_date", "2026-12-07", "order without repeats"),
        ("payload.data.0.days.2.data_date", "2026-12-09", "last day must be the table trade_date"),
        ("payload.data.0.row_count", 6725, "sum of the days"),
        ("payload.batch.coverage_start_date", "2026-12-01", "coverage"),
        ("payload.data.0.source_published_at", "2026-12-08T21:29:00", "timezone"),
    ],
)
def test_rules_the_schema_cannot_express_are_published_and_enforced(path, value, message) -> None:
    request = _changed(path, value)
    if "coverage" in path:
        request["payload"]["batch"]["coverage_end_date"] = "2026-12-08"

    with pytest.raises(ValidationError, match=message):
        validate_ingress_request(request)


def test_a_backfill_states_the_window_it_covers() -> None:
    request = _request()
    request["payload"]["batch"].update(
        delivery_mode="backfill",
        coverage_start_date="2026-12-04",
        coverage_end_date="2026-12-08",
    )

    assert validate_ingress_request(request).payload.batch.delivery_mode == "backfill"


def test_the_published_contract_lists_only_rules_that_apply_to_a_table() -> None:
    schema = get_contract_json_schema("panel_table", 1)
    rules = {rule["id"] for rule in schema["x-findb-semantic-rules"]}

    assert {
        "panel.single_data_date",
        "panel.days.ordered_window",
        "panel.row_count.sum",
        "panel.rows.layout",
        "panel.table.dataset_declared",
        "payload.serialized.max_bytes",
    } <= rules
    assert not [name for name in rules if name.startswith(("row.ohlc.", "batch.sequence."))]
    assert "payload.delivery_key.unique" not in rules
    batch = schema["$defs"]["PanelTableBatch"]
    assert {"source_raw_ref", "source_raw_sha256"} <= set(batch["required"])
    assert schema["$defs"]["PanelTablePayload"]["properties"]["data"]["maxItems"] == 1
    # The layout of a table comes from the dictionary, not from this contract.
    layout = schema["x-findb-panel-layout"]
    assert layout["format"] == "parquet"
    assert [column["name"] for column in layout["leading_columns"]] == [
        "data_date",
        "symbol",
        "source_label",
    ]
    assert "x-findb-panel-layout" not in get_contract_json_schema("intraday_partition", 1)


def test_each_table_name_is_accepted_as_a_universe_member() -> None:
    # The Fetcher lists each table as one member whose symbol is the table name, and
    # Source refuses the whole release when one symbol breaks the member schema.
    for table in load_panel_dictionary().tables:
        UniverseMemberInput(
            symbol=table.table,
            provider_symbol=table.table,
            exchange="TW",
            currency="TWD",
            asset_class="equity",
        )


def test_the_dictionary_defines_each_table_and_its_layout() -> None:
    dictionary = load_panel_dictionary()

    # A dataset's tables are the members of its daily plan.
    assert [table.table for table in dictionary.tables_for("tw_market_panel_early")] == [
        "price",
        "price_earning_ratio",
        "rotc_price",
        "cb_price",
        "intraday_odd_lot_trade",
        "after_market_odd_lot_trade",
        "tw_etf_nav_daily",
        "market_transaction_info",
        "limit_up_down_count",
        "benchmark_return",
        "futures_institutional_summary",
        "futures_institutional_summary_after_hours",
        "sellable_lending_quota",
        "change_transaction",
        "delayed_open_close",
        "financial_statement",
        "company_issued_share_history",
        "tpex_cmode",
        "trading_attention",
        "esb_attention_disposal",
        "disposal_information",
        "broker_transactions",
    ]
    assert [table.table for table in dictionary.tables_for("tw_market_panel_late")] == [
        "margin_transactions",
        "foreign_investors_shareholding",
        "security_lending",
        "intraday_lending_fee",
        "intraday_trading",
        "intraday_trading_stat",
        "margin_balance",
        "tw_credit_trading_daily",
        "qfii_top_and_industry",
        "margin_lending_auction",
        "security_lending_sell",
        "margin_short_sell_mark",
        "tw_etf_primary_market_snapshot",
        "tw_gov_bond_yield_curve_daily",
        "tw_etf_pcf_daily",
        "ceil_floor_unfilled",
        "short_sell_value",
        "stock_index_price",
        "stock_index_vol",
    ]
    margin = dictionary.table(TABLE)
    columns = margin.row_layout()
    assert columns[:3] == LEADING_COLUMNS
    assert [column.name for column in columns[3:6]] == [
        "margin_buy",
        "margin_sell",
        "margin_cash_repayment",
    ]
    # Every value may be missing for a security on a date; the key columns may not.
    assert [column.nullable for column in columns] == [False] * 3 + [True] * 16
    by_name = {field.field: field for field in margin.fields}
    assert (by_name["margin_buy"].type, by_name["margin_buy"].unit) == ("int64", "lot")
    assert (by_name["note"].type, by_name["margin_utilization_pct"].unit) == ("string", "percent")
    assert by_name["margin_buy"].source_key == "margin_transactions:融資買進"
    # FinLab's adjusted prices are not imported; FinDB derives its own.
    assert not [
        field.source_key
        for table in dictionary.tables
        for field in table.fields
        if field.source_key.startswith("etl:adj_")
    ]
    # FinLab's own market score is not imported (only flags, totals and market value are).
    assert "etl:finlab_tw_stock_market_ind" not in {
        field.source_key for table in dictionary.tables for field in table.fields
    }
    assert len({table.layout_sha256() for table in dictionary.tables}) == len(dictionary.tables)


def test_series_tables_keep_their_labels_and_amounts_state_their_scale() -> None:
    dictionary = load_panel_dictionary()
    futures = dictionary.table("futures_institutional_summary")
    assert futures is not None
    assert (futures.column_kind, futures.label_format) == ("series", "code")
    units = {field.field: field.unit for field in futures.fields}
    assert units["long_contracts"] == "contract"
    # FinLab publishes these amounts in thousands; they are stored as published.
    assert {name for name, unit in units.items() if unit == "thousand_twd"} == {
        name for name in units if name.endswith("_value_thousand")
    }
    index = dictionary.table("market_transaction_info")
    assert index is not None
    assert {field.field: field.unit for field in index.fields}["close_index"] == "point"
    renamed = dictionary.table("after_market_odd_lot_trade")
    assert renamed is not None and renamed.label_format == "code_name"


def test_only_a_table_finlab_skips_dates_of_is_sparse_and_full_keys_are_marked() -> None:
    dictionary = load_panel_dictionary()
    # FinLab publishes nothing for a trade date without any attention or disposal security.
    assert [table.table for table in dictionary.tables if table.sparse_days] == [
        "esb_attention_disposal"
    ]
    # Keys FinLab publishes no differential for are read whole every day.
    full = {
        field.source_key
        for table in dictionary.tables
        for field in table.fields
        if field.differential == "full"
    }
    assert full == {
        "change_transaction:變更交易",
        "change_transaction:分盤交易",
        "etl:full_cash_delivery_stock_filter",
        "esb_attention_disposal:注意有價證券",
        "esb_attention_disposal:處置有價證券",
        "etl:broker_transactions:top15_buy",
        "etl:broker_transactions:top15_sell",
        "etl:broker_transactions:buy_sell_ratio",
        "etl:broker_transactions:balance_index",
        "etl:lending_fee_volume",
    }
    # Scrape bookkeeping is not imported: the data source, FinLab's record version,
    # when and where FinLab captured a page, and the raw page itself.
    scrape = {
        "資料來源",
        "公司資料版本",
        "captured_at",
        "source_asof",
        "source_updated_at",
        "ref_url",
        "source_payload",
    }
    keys = {field.source_key for table in dictionary.tables for field in table.fields}
    assert not {key for key in keys if key.split(":")[-1] in scrape}
    # Two tables hold nothing else: a page snapshot and FinLab's own capture audit.
    assert dictionary.table("tw_tpex_etf_close_snapshot") is None
    assert dictionary.table("tw_etf_pcf_coverage") is None


def test_prices_that_cover_renminbi_classes_are_in_the_trading_currency() -> None:
    # TWSE classes whose code ends in K (such as 00636K) trade in renminbi, and
    # these tables publish them beside New Taiwan dollar securities.
    dictionary = load_panel_dictionary()
    quoted = {
        table.table: [field.field for field in table.fields if field.unit == "quote_currency"]
        for table in dictionary.tables
        if any(field.unit == "quote_currency" for field in table.fields)
    }
    assert quoted == {
        "price": ["turnover", "last_bid_price", "last_ask_price"],
        "intraday_odd_lot_trade": [
            "turnover",
            "open_price",
            "high_price",
            "low_price",
            "close_price",
            "last_bid_price",
            "last_ask_price",
        ],
        "after_market_odd_lot_trade": [
            "turnover",
            "trade_price",
            "last_bid_price",
            "last_ask_price",
        ],
        "tw_etf_nav_daily": ["nav"],
        "tw_etf_primary_market_snapshot": ["trade_price", "estimated_nav", "previous_nav"],
        "tw_etf_pcf_daily": ["nav"],
    }
    assert not {
        (table.table, field.field)
        for table in dictionary.tables
        if table.table in quoted
        for field in table.fields
        if field.unit == "twd"
    }


def test_a_series_whose_rows_differ_in_unit_says_the_label_names_it() -> None:
    dictionary = load_panel_dictionary()
    by_label = {
        (table.table, table.column_kind)
        for table in dictionary.tables
        for field in table.fields
        if field.unit == "by_label"
    }
    assert by_label == {("margin_balance", "series")}


def test_the_published_dictionary_carries_what_a_producer_needs() -> None:
    artifact = load_panel_dictionary().artifact()

    assert (artifact["artifact"], artifact["version"], artifact["rows_format"]) == (
        "panel_dictionary",
        1,
        "parquet",
    )
    price = next(table for table in artifact["tables"] if table["table"] == "price")
    assert price["layout_sha256"] == load_panel_dictionary().table("price").layout_sha256()
    assert price["mapping_sha256"] == load_panel_dictionary().table("price").mapping_sha256()
    assert (price["label_format"], price["column_kind"]) == ("code", "security")
    # The display name says the rows are per security, unlike the market summary table.
    assert "per-security" in price["name_en"] and "證券" in price["name_zh"]
    assert [column["name"] for column in price["columns"]][:4] == [
        "data_date",
        "symbol",
        "source_label",
        "trade_count",
    ]
    assert price["fields"][0]["source_key"] == "price:成交筆數"


def _dictionary_document() -> dict:
    return copy.deepcopy(load_panel_dictionary().model_dump(mode="json"))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["tables"].append(copy.deepcopy(d["tables"][0])), "table names must be unique"),
        (
            lambda d: d["tables"][0]["fields"].append(copy.deepcopy(d["tables"][0]["fields"][0])),
            "field names must be unique",
        ),
        (
            lambda d: d["tables"][0]["fields"][0].update(field="symbol"),
            "leading column name",
        ),
        (
            lambda d: d["tables"][0]["fields"][1].update(
                source_key=d["tables"][0]["fields"][0]["source_key"]
            ),
            "source keys must be unique",
        ),
        (lambda d: d["tables"][0]["fields"][0].update(type="decimal"), "type"),
        (lambda d: d["tables"][0].update(table="Price"), "table"),
        (lambda d: d["tables"][0].update(unknown=1), "unknown"),
        (
            lambda d: d["tables"][0].update(column_kind="series", label_format="code_name"),
            "series table keeps its labels",
        ),
    ],
)
def test_a_malformed_dictionary_fails_closed(change, message) -> None:
    document = _dictionary_document()
    change(document)

    with pytest.raises(ValidationError, match=message):
        parse_panel_dictionary(document)


def test_a_layout_changes_identity_when_a_field_is_added_or_retyped() -> None:
    document = _dictionary_document()
    before = parse_panel_dictionary(document).table("price").layout_sha256()

    retyped = copy.deepcopy(document)
    retyped["tables"][0]["fields"][0]["type"] = "double"
    described = copy.deepcopy(document)
    described["tables"][0]["fields"][0]["description_zh"] = "改寫的說明"

    assert parse_panel_dictionary(retyped).table("price").layout_sha256() != before
    # Text does not change what the stored columns are.
    assert parse_panel_dictionary(described).table("price").layout_sha256() == before


@pytest.mark.parametrize(
    "change",
    [
        lambda table: table["fields"][0].update(source_key="price:成交筆數_v2"),
        lambda table: table["fields"][0].update(unit="lot"),
        lambda table: table.update(label_format="code_name"),
        lambda table: table.update(non_trading_days=True),
        lambda table: table["fields"][0].update(type="double"),
    ],
)
def test_a_mapping_changes_identity_when_a_delivered_value_would_change(change) -> None:
    document = _dictionary_document()
    before = parse_panel_dictionary(document).table("price")
    change(document["tables"][0])
    after = parse_panel_dictionary(document).table("price")

    # A producer still on the old dictionary is told apart even when the stored
    # columns are the same.
    assert after.mapping_sha256() != before.mapping_sha256()


def test_text_shown_to_readers_does_not_change_the_mapping_identity() -> None:
    document = _dictionary_document()
    before = parse_panel_dictionary(document).table("price").mapping_sha256()
    document["tables"][0]["name_zh"] = "改寫的名稱"
    document["tables"][0]["fields"][0]["description_en"] = "Reworded."

    assert parse_panel_dictionary(document).table("price").mapping_sha256() == before


def test_marking_a_table_sparse_changes_when_dates_arrive_not_what_they_hold() -> None:
    document = _dictionary_document()
    before = parse_panel_dictionary(document).table("price")
    assert before.sparse_days is False
    document["tables"][0]["sparse_days"] = True
    after = parse_panel_dictionary(document).table("price")

    assert after.sparse_days is True
    # A producer on either side of the change delivers the same values.
    assert after.mapping_sha256() == before.mapping_sha256()
    assert after.layout_sha256() == before.layout_sha256()
    assert parse_panel_dictionary(document).artifact()["tables"][0]["sparse_days"] is True


def test_field_names_state_whose_holdings_and_which_day_a_quota_is_for() -> None:
    dictionary = load_panel_dictionary()
    foreign = [field.field for field in dictionary.table("foreign_investors_shareholding").fields]
    margin = [field.field for field in dictionary.table("margin_transactions").fields]

    # One combined ceiling for foreign and mainland-China investors, and a
    # separate one for mainland-China investors alone.
    assert "foreign_and_mainland_ownership_limit_pct" in foreign
    assert "mainland_ownership_limit_pct" in foreign
    assert not [name for name in foreign if name.startswith("foreign_") and "mainland" not in name]
    # The quotas published with a date apply on the next business day.
    assert {"next_session_margin_quota", "next_session_margin_short_quota"} <= set(margin)
    assert not {"margin_quota", "short_quota"} & set(margin)


def test_the_dictionary_decides_which_tables_a_dataset_stores() -> None:
    assert panel_table_refusal(validate_ingress_request(_request())) is None

    unknown = validate_ingress_request(_request(symbol="after_market_fixed_price"))
    assert "does not store panel table" in panel_table_refusal(unknown)

    other_dataset = _request()
    other_dataset["dataset_key"] = "tw_market_panel_early"
    assert "does not store panel table" in panel_table_refusal(
        validate_ingress_request(other_dataset)
    )

    stale = validate_ingress_request(_request(mapping_sha256="e" * 64))
    assert "dictionary other than the current one" in panel_table_refusal(stale)


async def _seed(test_session) -> dict:
    test_session.add(
        DatasetRegistry(
            dataset_key=DATASET,
            name="TW market panels (late)",
            asset_class="equity",
            market="TW",
            frequency="daily",
            is_active=True,
            config=_dataset_config(),
        )
    )
    _, api_key = await create_source_client(
        test_session,
        name="panel-source-client",
        owner="tests",
        source_name="finlab",
        allowed_datasets=[DATASET],
        rate_limit_requests=100,
        rate_limit_window=60,
        commit=False,
    )
    await test_session.commit()
    return {get_settings().API_KEY_HEADER: api_key}


@pytest.mark.asyncio
async def test_an_accepted_table_is_retained_as_its_description_only(
    owned_client: AsyncClient,
    test_session,
) -> None:
    headers = await _seed(test_session)
    request = _request()

    response = await owned_client.post("/api/v1/source/ingest", headers=headers, json=request)

    assert response.status_code == 202, response.text
    body = response.json()
    attempt = await test_session.get(IngestionAttempt, UUID(body["attempt_id"]))
    run = await test_session.get(IngestionRun, UUID(body["run_id"]))
    raw = await test_session.get(RawMarketPayload, run.raw_payload_id)
    assert attempt.status == "accepted"
    assert (run.schema_id, run.schema_version, run.raw_records) == ("panel_table", 1, 1)
    # The rows stay in the bucket; nothing is indexed until a normalizer proves them.
    assert raw.payload["data"][0]["rows_ref"] == ROWS_REF
    assert raw.payload["data"][0]["days"] == request["payload"]["data"][0]["days"]
    assert await test_session.scalar(select(func.count()).select_from(PanelPartition)) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"symbol": "price"},
        {"symbol": "after_market_fixed_price"},
        {"mapping_sha256": "e" * 64},
    ],
)
@pytest.mark.asyncio
async def test_a_dataset_refuses_a_table_or_mapping_the_dictionary_does_not_give_it(
    owned_client: AsyncClient,
    test_session,
    change,
) -> None:
    headers = await _seed(test_session)

    response = await owned_client.post(
        "/api/v1/source/ingest", headers=headers, json=_request(**change)
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INGRESS_SCHEMA_NOT_ALLOWED"
    assert await test_session.scalar(select(func.count()).select_from(RawMarketPayload)) == 0


@pytest.mark.asyncio
async def test_an_exact_retry_of_an_accepted_table_survives_a_mapping_change(
    owned_client: AsyncClient,
    test_session,
    monkeypatch,
) -> None:
    headers = await _seed(test_session)
    request = _request()
    first = await owned_client.post("/api/v1/source/ingest", headers=headers, json=request)
    assert first.status_code == 202, first.text

    # The dictionary moves on before the producer learns its delivery was accepted.
    document = _dictionary_document()
    margin = next(table for table in document["tables"] if table["table"] == TABLE)
    margin["fields"][0]["source_key"] = "margin_transactions:融資買進_v2"
    changed = parse_panel_dictionary(document)
    monkeypatch.setattr(ingress_contracts, "load_panel_dictionary", lambda: changed)
    assert changed.table(TABLE).mapping_sha256() != MAPPING

    retry = await owned_client.post("/api/v1/source/ingest", headers=headers, json=request)
    assert retry.status_code in (200, 202), retry.text
    assert retry.json()["run_id"] == first.json()["run_id"]

    # A delivery not accepted before must use the current mapping.
    fresh = _request()
    fresh["idempotency_key"] += ":again"
    refused = await owned_client.post("/api/v1/source/ingest", headers=headers, json=fresh)
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "INGRESS_SCHEMA_NOT_ALLOWED"
    assert await test_session.scalar(select(func.count()).select_from(RawMarketPayload)) == 1
