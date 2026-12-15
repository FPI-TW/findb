"""TPEx: the TPEx index daily levels and the OTC market volume, each month response
serving every day of it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

import httpx

from findb_fetcher.provider_adapters.tw_official import Table, TwOfficialAdapter
from findb_fetcher.providers import tpex

INDEX_DATASET = "tw_tpex_index_eod"
SUMMARY_DATASET = "tw_tpex_institutional_summary"
STOCK_DATASET = "tw_tpex_institutional_stock"


class TpexAdapter(TwOfficialAdapter):
    provider = "tpex"
    index_dataset = INDEX_DATASET
    index_symbol = "^TWOII"
    exchange = "TPEX"
    table_datasets = {"summary": SUMMARY_DATASET, "stock": STOCK_DATASET}
    volume_symbol = "tradingIndexRpk"
    volume_since = tpex.TPEX_VOLUME_SINCE

    def fetch_index_month(
        self,
        http: httpx.Client,
        *,
        day: date,
        max_response_bytes: int,
        on_http_rate_limited: Callable[[], None] | None,
        on_observed_bytes: Callable[..., None] | None,
    ) -> bytes:
        return tpex.fetch_index_month(
            http,
            day=day,
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
            on_observed_bytes=on_observed_bytes,
        )

    def index_row(self, raw: bytes, day: date) -> dict[str, Any]:
        return tpex.index_row(raw, day)

    def index_month_url(self, month: date) -> str:
        return tpex.index_month_url(month)

    def validate_month(self, raw: bytes, month: date) -> None:
        tpex.index_rows(raw, month)

    def fetch_volume_month(
        self,
        http: httpx.Client,
        *,
        day: date,
        max_response_bytes: int,
        on_http_rate_limited: Callable[[], None] | None,
        on_observed_bytes: Callable[..., None] | None,
    ) -> bytes:
        return tpex.fetch_volume_month(
            http,
            day=day,
            max_response_bytes=max_response_bytes,
            on_http_rate_limited=on_http_rate_limited,
            on_observed_bytes=on_observed_bytes,
        )

    def volume_row(self, raw: bytes, day: date) -> dict[str, Any]:
        return tpex.volume_row(raw, day)

    def table(self, kind: str) -> Table:
        if kind == "summary":
            return Table(
                "summary",
                "insti_summary",
                tpex.fetch_summary,
                tpex.summary_categories,
                tpex.summary_url,
            )
        return Table(
            "stock", "insti_daily_trade", tpex.fetch_stock, tpex.stock_rows, tpex.stock_url
        )
