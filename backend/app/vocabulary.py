"""Canonical vocabulary normalization shared by models and normalizers."""

import re

KNOWN_ASSET_CLASSES = (
    "bond",
    "crypto",
    "equity",
    "etf",
    "future",
    "fx",
    "index",
    "macro",
    "mixed",
)

KNOWN_MARKETS = (
    "CN",
    "CRYPTO",
    "HK",
    "MACRO",
    "TW",
    "US",
)

# Shared by the registry and the Dashboard, including retired datasets with history.
DATASET_NAMES = {
    "hk_equity_eod": "港股日K（FactSet）",
    "hk_equity_fmp_eod": "港股日K（FMP）",
    "hk_equity_official_eod": "港股交易所日行情",
    "hk_index_changes": "恒指成分股變動",
    "hk_index_constituents": "恒指成分股名單",
    "hk_index_eod": "港股指數日K",
    "tw_equity_bar_1m": "台股 1 分 K",
    "tw_equity_eod": "台股日K",
    "tw_equity_minute": "台股分鐘 K（已退役）",
    "tw_equity_tick": "台股逐筆成交",
    "tw_etf_bar_1m": "台股 ETF 1 分 K",
    "tw_etf_eod": "台股 ETF 日K",
    "tw_etf_minute": "台股 ETF 分鐘 K（已退役）",
    "tw_etf_tick": "台股 ETF 逐筆成交",
    "tw_futures_eod": "台灣期貨日K",
    "tw_market_panel_early": "台股每日面板表（20:00 前發布）",
    "tw_market_panel_late": "台股每日面板表（20:00 後發布）",
    "tw_tpex_index_eod": "櫃買指數日K",
    "tw_tpex_institutional_stock": "上櫃三大法人個股買賣超",
    "tw_tpex_institutional_summary": "上櫃三大法人買賣金額",
    "tw_twse_index_eod": "加權指數日K",
    "tw_twse_institutional_stock": "上市三大法人個股買賣超",
    "tw_twse_institutional_summary": "上市三大法人買賣金額",
    "us_corporate_action": "美股分割與股息",
    "us_dollar_index_eod": "美元指數日K",
    "us_equity_eod": "美股日K（Twelve Data 補缺）",
    "us_equity_fmp_eod": "美股日K（FMP）",
    "us_index_eod": "美股指數日K",
}

ASSET_CLASS_PATTERN = r"^[a-z][a-z0-9_]{1,19}$"
MARKET_PATTERN = r"^[A-Z][A-Z0-9_]{1,9}$"
SOURCE_NAME_PATTERN = r"^[a-z0-9_]+$"

_ASSET_CLASS_RE = re.compile(ASSET_CLASS_PATTERN)
_MARKET_RE = re.compile(MARKET_PATTERN)


def sql_asset_class_check(column_name: str) -> str:
    return f"{column_name} ~ '{ASSET_CLASS_PATTERN}'"


def sql_market_check(column_name: str) -> str:
    return f"{column_name} ~ '{MARKET_PATTERN}'"


def normalize_asset_class(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    if not _ASSET_CLASS_RE.fullmatch(normalized):
        raise ValueError(f"Unsupported asset_class: {value!r}")
    return normalized


def normalize_market(value: str | None) -> str:
    normalized = str(value or "").strip().upper()
    if not _MARKET_RE.fullmatch(normalized):
        raise ValueError(f"Unsupported market: {value!r}")
    return normalized
