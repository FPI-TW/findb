"""Official exchange snapshots; classification and mapping never shrink coverage silently."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Collection, Iterable, Mapping
from datetime import date, datetime
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from findb_fetcher import xlsx

NASDAQ_URLS = (
    "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
    "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
)
# Nasdaq's current trade halts across US listing markets (#593): a halt stays listed
# until the issue resumes, so a long suspension is still present.
NASDAQ_HALTS_URL = "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts"
# Twelve Data's public Nasdaq directory across countries. A symbol it lists under more
# than one MIC needs that MIC named, or a request may resolve to an empty listing (#593).
TWELVE_DATA_NASDAQ_LISTINGS_URL = "https://api.twelvedata.com/stocks?exchange=NASDAQ"
_NASDAQ_HALTS_NS = "{http://www.nasdaqtrader.com/}"
HKEX_URL = (
    "https://www.hkex.com.hk/eng/services/trading/securities/securitieslists/ListOfSecurities.xlsx"
)
TW_COMPANY_URLS = (
    "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
    "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
)
# ISIN class queries by market and security type, listed first and OTC second. The complete
# ``C_public.jsp`` pages are 97% warrants and take minutes to reach the Fetcher hosts.
_TW_ISIN_CLASS_QUERY = (
    "https://isin.twse.com.tw/isin/class_main.jsp?owncode=&stockname=&isincode="
    "&market={market}&issuetype={issuetype}&industry_code=&Page=1&chklike=Y"
)
TW_ISIN_STOCK_URLS = tuple(
    _TW_ISIN_CLASS_QUERY.format(market=market, issuetype=issuetype)
    for market, issuetype in ((1, "1"), (2, "4"))
)
TW_ISIN_ETF_URLS = tuple(
    _TW_ISIN_CLASS_QUERY.format(market=market, issuetype=issuetype)
    for market, issuetype in ((1, "I"), (2, "3"))
)
_TW_ISIN_CLASS_COLUMNS = (
    "頁面編號",
    "國際證券編碼",
    "有價證券代號",
    "有價證券名稱",
    "市場別",
    "有價證券別",
    "產業別",
    "公開發行/上市(櫃)/發行日",
    "CFICode",
    "備註",
)
TAIFEX_URL = "https://openapi.taifex.com.tw/v1/DailyMarketReportFut"
# FinLab's public index of what it has published; evidence of the panel tables' keys.
FINLAB_REVISION_INDEX_URL = "https://r2.finlab.finance/data-revisions/v1/finlab_tw_stock_item.json"
FINLAB_PANEL_DATASETS = ("tw_market_panel_early", "tw_market_panel_late")
TAIFEX_HISTORY_URL = "https://www.taifex.com.tw/cht/3/futDataDown"
# Official reports that answer HTTP 200 with an empty body before publication.
EMPTY_OFFICIAL_SNAPSHOT_URLS = frozenset({TAIFEX_URL})
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
# ISO 10383 links these Nasdaq listing segments to operating MIC XNAS.
NASDAQ_LISTING_SEGMENTS = frozenset({"XNCM", "XNGS", "XNMS"})
# Listed partnerships and royalty trusts trade as common units; the official lists
# name them common stock, so their provider types are equities too.
TWELVE_DATA_EQUITY_TYPES = frozenset(
    {
        "Common Stock",
        "REIT",
        "American Depositary Receipt",
        "Depositary Receipt",
        "Limited Partnership",
        "Trust",
    }
)
# Explicitly outside the US equity scope; any other unmappable listing stays an expected gap.
TWELVE_DATA_OUT_OF_SCOPE_TYPES = frozenset(
    {"Preferred Stock", "Warrant", "Right", "Unit", "Exchange-Traded Note"}
)
_NASDAQ_TRAILING_RIGHT_OR_UNIT = re.compile(r"\b(?:right|unit)s?\b[.\s]*$")
_NASDAQ_FUND_NAME = re.compile(r"\bfund\b|\bclosed[- ]end\b|\btrust\b|\bbeneficial interest\b")
_COMPANY_NAME_FILLER = re.compile(
    r"\b(?:inc|corp|corporation|company|co|ltd|limited|plc|the|class|common|stock|shares?|ordinary"
    r"|a|b|holdings?|group|llc|sa|nv|adr|american|depositary|and|of|acquisition)\b"
)


class UniverseSnapshotError(ValueError):
    """An official snapshot cannot be classified without losing evidence."""


def official_snapshot_dataset(url: str, datasets: Collection[str] = ()) -> str:
    """The dataset whose raw scope stores one official snapshot URL.

    The HKEX list serves FactSet's HK feed and the exchange's own, and the Nasdaq
    directories Twelve Data's US feed and FMP's; the runtime's installed ``datasets``
    say which provider observed it.
    """
    if url in NASDAQ_URLS or url in {NASDAQ_HALTS_URL, TWELVE_DATA_NASDAQ_LISTINGS_URL}:
        return "us_equity_fmp_eod" if "us_equity_fmp_eod" in datasets else "us_equity_eod"
    if url == HKEX_URL:
        if "hk_equity_fmp_eod" in datasets:
            return "hk_equity_fmp_eod"
        return "hk_equity_official_eod" if "hk_equity_official_eod" in datasets else "hk_equity_eod"
    if url == TAIFEX_URL:
        return "tw_futures_eod"
    if url == FINLAB_REVISION_INDEX_URL:
        installed = [dataset for dataset in FINLAB_PANEL_DATASETS if dataset in datasets]
        return installed[0] if installed else FINLAB_PANEL_DATASETS[0]
    return "tw_etf_eod" if url in TW_ISIN_ETF_URLS else "tw_equity_eod"


def nasdaq_halt(body: bytes, symbol: str, day: date) -> dict[str, str] | None:
    """The halt that kept ``symbol`` from trading through ``day``, if the feed lists one.

    Only a halt dated before the trade date that has not resumed by it covers the
    whole session; a halt on the day itself may follow trades.
    """
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise UniverseSnapshotError("Nasdaq halts feed declares a document type")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise UniverseSnapshotError("Nasdaq halts feed is not XML") from exc

    def field(item: ET.Element, name: str) -> str:
        return (item.findtext(_NASDAQ_HALTS_NS + name) or "").strip()

    def parsed(value: str) -> date | None:
        try:
            return datetime.strptime(value, "%m/%d/%Y").date() if value else None
        except ValueError as exc:
            raise UniverseSnapshotError("Nasdaq halts feed date is invalid") from exc

    for item in root.iter("item"):
        if field(item, "IssueSymbol") != symbol:
            continue
        halted, resumed = parsed(field(item, "HaltDate")), parsed(field(item, "ResumptionDate"))
        if halted is not None and halted < day and (resumed is None or resumed > day):
            return {
                name: field(item, name)
                for name in (
                    "IssueSymbol",
                    "IssueName",
                    "Market",
                    "HaltDate",
                    "HaltTime",
                    "ReasonCode",
                    "ResumptionDate",
                )
            }
    return None


def nasdaq_halt_evidence(
    body: bytes, *, symbol: str, source_symbol: str, day: date, observed_at: datetime
) -> dict[str, str] | None:
    """Source no-data evidence for a listing ``nasdaq_halt`` finds halted through ``day``."""
    halt = nasdaq_halt(body, symbol, day)
    if halt is None:
        return None
    return {
        "url": NASDAQ_HALTS_URL,
        "sha256": checksum(body),
        "observed_at": observed_at.isoformat(),
        "source_symbol": source_symbol,
        "trade_date": day.isoformat(),
        "source_status": "halted",
        "source_excerpt": canonical_bytes(halt).decode()[:500],
    }


def canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def checksum(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _member(
    symbol: str,
    exchange: str,
    currency: str,
    asset: str,
    classification: str,
    *,
    listed_date: date | None = None,
) -> dict[str, Any]:
    member = {
        "symbol": symbol,
        "provider_symbol": symbol,
        "exchange": exchange,
        "currency": currency,
        "asset_class": asset,
        "classification": classification,
        "mapping_status": "gap",
    }
    if listed_date is not None:
        member["listed_date"] = listed_date.isoformat()
    return member


def _isin_listed_date(value: str) -> date:
    """A member's 上市日 decides its first plan date; it is required, never assumed."""
    matched = re.fullmatch(r"([0-9]{4})/([0-9]{2})/([0-9]{2})", value.strip())
    if matched is None:
        raise UniverseSnapshotError("Taiwan listing date is missing or malformed")
    try:
        return date(*(int(part) for part in matched.groups()))
    except ValueError:
        raise UniverseSnapshotError("Taiwan listing date is missing or malformed") from None


def nasdaq_effective_date(raw: bytes, *, observed_date: date) -> date:
    matched = re.search(rb"File Creation Time: ([0-9]{8})", raw)
    if matched is None:
        raise UniverseSnapshotError("Nasdaq snapshot timestamp is absent")
    day = datetime.strptime(matched.group(1).decode(), "%m%d%Y").date()
    if day > observed_date:
        raise UniverseSnapshotError("Nasdaq snapshot is future-dated")
    return day


def parse_nasdaq(raw: bytes, *, other: bool = False) -> list[dict[str, Any]]:
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text), delimiter="|")
    required = {"Security Name", "Test Issue", "ETF", "ACT Symbol" if other else "Symbol"}
    if not required.issubset(reader.fieldnames or []):
        raise UniverseSnapshotError("Nasdaq directory columns changed")
    exchanges = {"A": "XASE", "N": "XNYS", "P": "ARCX", "Z": "BATS", "V": "IEXG"}
    members = []
    for row in reader:
        symbol = row.get("ACT Symbol" if other else "Symbol", "")
        if symbol.startswith("File Creation Time"):
            continue
        name = row["Security Name"].lower()
        if row["Test Issue"] == "Y" or row["ETF"] == "Y" or "$" in symbol:
            continue
        if any(
            word in name
            for word in (
                "preferred",
                "preference",
                " pfd",
                "warrant",
                " rights",
                " units",
                " notes",
                " debenture",
                "depositary share representing",
                " closed-end",
                " etn",
            )
        ):
            continue
        # An ADR name can end with the unit it represents ("each representing one Unit").
        if _NASDAQ_TRAILING_RIGHT_OR_UNIT.search(name) and "depositar" not in name:
            continue
        exchange = exchanges.get(row.get("Exchange", "")) if other else "XNAS"
        if exchange is None:  # OTC/unknown markets are outside the requested major exchanges.
            continue
        if not re.fullmatch(r"[A-Za-z0-9.:-]{1,50}", symbol):
            raise UniverseSnapshotError("Nasdaq symbol needs an explicit canonical mapping")
        adr = any(term in name for term in ("american depositary", "american depository", " adr"))
        common = any(
            term in name
            for term in (
                "common stock",
                "common shares",
                "ordinary shares",
                "class a shares",
                "class b shares",
            )
        )
        classification = "adr" if adr else "ordinary" if common else "classification_gap"
        members.append(_member(symbol, exchange, "USD", "equity", classification))
    if not members:
        raise UniverseSnapshotError("Nasdaq directory is empty")
    return members


# Longest member name Source keeps (``UniverseMemberInput.name``, #919).
MEMBER_NAME_LENGTH = 200


def nasdaq_security_names(raw: bytes, *, other: bool = False) -> dict[str, str]:
    """Official security names, which members leave out of the published contract."""
    column = "ACT Symbol" if other else "Symbol"
    return {
        row[column]: row.get("Security Name") or ""
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), delimiter="|")
    }


def _xlsx_rows(raw: bytes) -> list[dict[str, str]]:
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise UniverseSnapshotError("HKEX snapshot exceeds size limit")
    try:
        return xlsx.first_sheet_rows(raw)
    except xlsx.XlsxError as exc:
        raise UniverseSnapshotError(f"HKEX {exc}") from exc


def parse_hkex(raw: bytes, *, observed_date: date) -> tuple[date, list[dict[str, Any]]]:
    rows = _xlsx_rows(raw)
    texts = " ".join(value for row in rows[:12] for value in row.values())
    numeric_date = re.search(r"(\d{2})/(\d{2})/(\d{4})", texts)
    matched = re.search(r"(\d{1,2})[ /-]([A-Za-z]{3,9})[ /-](\d{4})", texts)
    if matched is None and numeric_date is None:
        raise UniverseSnapshotError("HKEX snapshot publication date is absent")
    if numeric_date is not None:
        snapshot_date = datetime.strptime("/".join(numeric_date.groups()), "%d/%m/%Y").date()
    for fmt in () if numeric_date is not None else ("%d %b %Y", "%d %B %Y"):
        try:
            assert matched is not None
            snapshot_date = datetime.strptime(" ".join(matched.groups()), fmt).date()
            break
        except ValueError:
            pass
    else:
        if numeric_date is None:
            raise UniverseSnapshotError("HKEX publication date is invalid")
    if snapshot_date > observed_date:
        raise UniverseSnapshotError("HKEX snapshot is future-dated")
    members = []
    for row in rows:
        code = row.get("A", "")
        if row.get("C") != "Equity":
            continue
        if not code.isdigit() or len(code) > 5 or row.get("Q") not in {"HKD", "CNY", "RMB", "USD"}:
            raise UniverseSnapshotError("HKEX equity identity or currency is invalid")
        name = row.get("B", "").lower()
        if "preference" in name or "preferred" in name:
            continue
        members.append(
            _member(
                code.zfill(5),
                "XHKG",
                "CNY" if row["Q"] == "RMB" else row["Q"],
                "equity",
                row["D"]
                if row.get("D")
                in {
                    "Main Board",
                    "GEM",
                    "Equity Securities (Main Board)",
                    "Equity Securities (GEM)",
                }
                else "classification_gap",
            )
        )
    if not members:
        raise UniverseSnapshotError("HKEX equity snapshot is empty")
    return snapshot_date, members


class _ISINParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.row: list[str] = []
        self.cell: list[str] | None = None
        # The closing tag follows the last row; a cut-off page never reaches it.
        self.complete = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"}:
            self.cell = []

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self.cell is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.row:
            self.rows.append(self.row)
        elif tag == "html":
            self.complete = True


def parse_tw_companies(raw: bytes, *, otc: bool = False) -> list[dict[str, Any]]:
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise UniverseSnapshotError("Taiwan company snapshot is empty")
    members = []
    for row in rows:
        symbol = str(row.get("SecuritiesCompanyCode" if otc else "公司代號", "")).strip()
        if not otc and re.fullmatch(r"91[0-9]{4}", symbol):
            continue  # The official company table also carries TDRs, outside ordinary-share scope.
        if not re.fullmatch(r"[0-9]{4}", symbol):
            raise UniverseSnapshotError("Taiwan ordinary company identity is invalid")
        members.append(_member(symbol, "ROCO" if otc else "XTAI", "TWD", "equity", "ordinary"))
    return members


def _isin_class_rows(raw: bytes, *, otc: bool, security_type: str) -> list[list[str]]:
    """Rows of one ISIN class query, proven to answer the market and type asked.

    The query parameters are undocumented, so a response is only trusted when its
    columns, its row numbering and every row's 市場別／有價證券別 match the request. A
    query without results answers HTTP 200 with a redirect page and no table.
    """
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise UniverseSnapshotError("ISIN snapshot exceeds size limit")
    parser = _ISINParser()
    parser.feed(raw.decode("cp950"))
    parser.close()
    if len(parser.rows) < 2 or tuple(parser.rows[0]) != _TW_ISIN_CLASS_COLUMNS:
        raise UniverseSnapshotError("ISIN class query is empty or its columns changed")
    if not parser.complete:
        raise UniverseSnapshotError("ISIN class query page is incomplete")
    rows = parser.rows[1:]
    market = "上櫃" if otc else "上市"
    for number, row in enumerate(rows, 1):
        if (
            len(row) != len(_TW_ISIN_CLASS_COLUMNS)
            or row[0] != str(number)
            or row[4] != market
            or row[5] != security_type
        ):
            raise UniverseSnapshotError("ISIN class query row differs from the request")
    return rows


def parse_tw_ordinary(raw: bytes, *, otc: bool = False) -> list[dict[str, Any]]:
    members = []
    for row in _isin_class_rows(raw, otc=otc, security_type="股票"):
        # CFI ES is an equity share. Depositary receipts ED and preferred EP are excluded,
        # including four-digit TDR codes; code length alone is not classification evidence.
        cfi = row[8]
        if cfi.startswith(("ED", "EP")):
            continue
        if re.fullmatch(r"[0-9]{4,6}[A-Z]?", row[2]) is None:
            raise UniverseSnapshotError("Taiwan stock identity is invalid")
        member = _member(
            row[2],
            "ROCO" if otc else "XTAI",
            "TWD",
            "equity",
            "ordinary" if cfi.startswith("ES") else "classification_gap",
            listed_date=_isin_listed_date(row[7]),
        )
        members.append(member)
    if not members:
        raise UniverseSnapshotError("Taiwan ordinary stock query has no shares")
    return members


def parse_tw_etfs(raw: bytes, *, otc: bool = False) -> list[dict[str, Any]]:
    members = []
    # The ETF type includes active, leveraged/inverse and bond ETFs; ETNs are another type.
    for row in _isin_class_rows(raw, otc=otc, security_type="ETF"):
        if re.fullmatch(r"[0-9]{4,6}[A-Z]?", row[2]) is None:
            raise UniverseSnapshotError("Taiwan ETF identity is invalid")
        members.append(
            _member(
                row[2],
                "ROCO" if otc else "XTAI",
                "TWD",
                "etf",
                "ETF",
                listed_date=_isin_listed_date(row[7]),
            )
        )
    return members


def twelve_data_listing_mics(raw: bytes) -> dict[str, str]:
    """The Nasdaq segment MIC of each USD symbol Twelve Data lists under several MICs.

    Only an unambiguous US segment listing decides; any other symbol maps to nothing,
    and its requests stay as they are.
    """
    value = json.loads(raw)
    rows = value.get("data") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        raise UniverseSnapshotError("Twelve Data listing directory shape invalid")
    listings: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("currency") == "USD":
            listings.setdefault(str(row.get("symbol", "")), []).append(row)
    mics = {}
    for symbol, listed in listings.items():
        if len({str(row.get("mic_code", "")) for row in listed}) < 2:
            continue
        segments = {
            str(row["mic_code"])
            for row in listed
            if row.get("country") == "United States"
            and row.get("mic_code") in NASDAQ_LISTING_SEGMENTS
        }
        if len(segments) == 1:
            mics[symbol] = segments.pop()
    return mics


def canonical_twelve_data_mic(mic: str) -> str:
    """Map only Nasdaq listing segments to their official operating MIC."""
    return "XNAS" if mic in NASDAQ_LISTING_SEGMENTS else mic


def _index_catalogue(
    catalogue: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str, str], list[Mapping[str, Any]]]:
    indexed: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for row in catalogue:
        symbol = str(row.get("symbol", ""))
        exchange = str(row.get("mic_code", row.get("exchange", "")))
        currency = str(row.get("currency", ""))
        exchange = canonical_twelve_data_mic(exchange)
        indexed.setdefault((symbol, exchange, currency), []).append(row)
    return indexed


def _same_company(official_name: str, catalogue_name: object) -> bool:
    def core(name: str) -> str:
        return " ".join(
            _COMPANY_NAME_FILLER.sub(" ", re.sub(r"[^a-z0-9 ]", " ", name.lower())).split()
        )

    return bool(core(official_name)) and core(official_name) == core(str(catalogue_name or ""))


def _us_candidates(
    member: Mapping[str, Any],
    indexed: Mapping[tuple[str, str, str], list[Mapping[str, Any]]],
    official_names: Mapping[str, str],
) -> list[Mapping[str, Any]]:
    """The exact listing, else the only one under another exchange naming the same company.

    The catalogue lags exchange transfers, but a ticker on another venue is often an unrelated
    issuer, so a different exchange only maps when the company name also agrees.
    """
    exact = indexed.get((member["symbol"], member["exchange"], member["currency"]), [])
    if exact:
        return exact
    elsewhere = [
        row
        for (symbol, _, currency), rows in indexed.items()
        if symbol == member["symbol"] and currency == member["currency"]
        for row in rows
    ]
    official_name = official_names.get(member["symbol"], "")
    if len(elsewhere) == 1 and _same_company(official_name, elsewhere[0].get("name")):
        return elsewhere
    return []


def scope_us_members(
    members: Iterable[dict[str, Any]],
    catalogue: Iterable[Mapping[str, Any]],
    *,
    official_names: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Drop only listings the US equity scope excludes; other gaps stay expected."""
    indexed = _index_catalogue(catalogue)
    listed = {symbol for symbol, _, _ in indexed}
    result = []
    for member in members:
        candidates = _us_candidates(member, indexed, official_names)
        if len(candidates) == 1 and candidates[0].get("type") in TWELVE_DATA_OUT_OF_SCOPE_TYPES:
            continue
        # A fund the provider also lists as an equity (such as a BDC) remains in scope.
        if member["symbol"] not in listed and _NASDAQ_FUND_NAME.search(
            official_names.get(member["symbol"], "").lower()
        ):
            continue
        result.append(member)
    return result


# Security name words the official US directories already exclude.
_US_EXCLUDED_NAME_WORDS = (
    "preferred",
    "preference",
    " pfd",
    "warrant",
    " rights",
    " units",
    " notes",
    " debenture",
    "depositary share representing",
    " closed-end",
    " etn",
)
# Catalogue symbols of warrants, units, rights and preferred shares, whatever type they carry.
# Share classes use a dot (BRK.B); a dash names a preferred series (C-R, KREF-A).
_CATALOGUE_EXCLUDED_SUFFIX = re.compile(
    r"\.(?:WT|WS|W|U|UN|R|RT|PR)(?:\.[A-Z]+)?$|\.PR|-[A-Z]{1,2}$"
)
# Nasdaq fifth letters: W warrant, U unit, R right, M/N/O/P preferred.
_NASDAQ_EXCLUDED_FIFTH = frozenset("WURMNOP")
# Exchange test issues (Nasdaq Z?ZZT and the NYSE/Cboe *TEST tickers).
_TEST_SYMBOL = re.compile(r"^Z[A-Z]ZZT$|TEST")
# Listed venues of the US equity scope; OTC markets are outside it.
_US_LISTED_EXCHANGES = frozenset({"NASDAQ", "NYSE", "IEX", "CBOE"})


def catalogue_supplement(
    catalogue: Iterable[Mapping[str, Any]], members: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Listed US equities the catalogue serves that no official member names.

    The official list measures gaps; these are requested too and never expected.
    The catalogue's types are noisy, so warrants, units, rights, preferred shares
    and test issues are dropped by name and symbol as the official lists drop them.
    """
    listed = {
        value
        for member in members
        for value in (member["symbol"], member.get("provider_symbol"))
        if value
    }
    found: dict[str, dict[str, Any]] = {}
    for row in sorted(
        catalogue,
        # One row per symbol; a venue other than IEX names the primary listing.
        key=lambda row: (str(row.get("symbol", "")), str(row.get("mic_code", "")) == "IEXG"),
    ):
        symbol = str(row.get("symbol", ""))
        name = " " + str(row.get("name", "")).lower()
        mic = canonical_twelve_data_mic(str(row.get("mic_code", "")))
        if (
            symbol in found
            or symbol in listed
            or row.get("type") not in TWELVE_DATA_EQUITY_TYPES
            or str(row.get("exchange", "")) not in _US_LISTED_EXCHANGES
            or row.get("currency") != "USD"
            or not re.fullmatch(r"[A-Za-z0-9.:-]{1,50}", symbol)
            or _CATALOGUE_EXCLUDED_SUFFIX.search(symbol)
            or _TEST_SYMBOL.search(symbol)
            or mic == "XNAS"
            and len(symbol) == 5
            and symbol[-1] in _NASDAQ_EXCLUDED_FIFTH
            or any(word in name for word in _US_EXCLUDED_NAME_WORDS)
            or _NASDAQ_TRAILING_RIGHT_OR_UNIT.search(name)
            and "depositar" not in name
        ):
            continue
        found[symbol] = {
            **_member(
                symbol,
                mic,
                "USD",
                "equity",
                "adr" if "Depositary" in str(row["type"]) else "ordinary",
            ),
            "provider_symbol": symbol,
            "mapping_status": "mapped",
        }
    return [found[symbol] for symbol in sorted(found)]


def map_catalogue(
    members: Iterable[dict[str, Any]],
    catalogue: Iterable[Mapping[str, Any]],
    *,
    us_official_names: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Retain every expected member; only verified catalogue listings become mapped."""
    indexed = _index_catalogue(catalogue)
    result = []
    for member in members:
        member = dict(member)
        # HKEX numeric canonical code keeps zeros; provider catalogue is joined by numeric code.
        candidates = (
            _us_candidates(member, indexed, us_official_names)
            if us_official_names is not None
            else indexed.get((member["symbol"], member["exchange"], member["currency"]), [])
        )
        if member["exchange"] == "XHKG" and not candidates:
            candidates = [
                row
                for (symbol, exchange, currency), rows in indexed.items()
                if symbol.isdigit()
                and symbol.zfill(5) == member["symbol"]
                and exchange == "XHKG"
                and currency == member["currency"]
                for row in rows
            ]
        if len(candidates) == 1:
            row = candidates[0]
            if row.get("type") in TWELVE_DATA_EQUITY_TYPES:
                # Directory names are free text; the provider type settles what they leave open.
                if member["classification"] == "classification_gap":
                    member["classification"] = (
                        "adr" if "Depositary" in str(row["type"]) else "ordinary"
                    )
                member["provider_symbol"] = str(row.get("provider_symbol", row["symbol"]))
                member["mapping_status"] = "mapped"
        result.append(member)
    return result


def universe_request(
    *,
    dataset_key: str,
    provider: str,
    effective_date: date,
    observed_at: datetime,
    source_timezone: str,
    snapshots: Mapping[str, bytes],
    members: list[dict[str, Any]],
    supplementary: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    try:
        zone = ZoneInfo(source_timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise UniverseSnapshotError("universe timezone is invalid") from exc
    if (
        observed_at.tzinfo is None
        or observed_at.utcoffset() is None
        or effective_date > observed_at.astimezone(zone).date()
        or not members
    ):
        raise UniverseSnapshotError("universe date, clock or members are invalid")
    ordered = sorted(
        members, key=lambda member: (member["symbol"], member.get("contract_code", ""))
    )
    return {
        "version": 1,
        "dataset_key": dataset_key,
        "provider": provider,
        "effective_date": effective_date.isoformat(),
        "observed_at": observed_at.isoformat(),
        "source_timezone": source_timezone,
        "evidence": [
            {"url": url, "sha256": checksum(raw)} for url, raw in sorted(snapshots.items())
        ],
        "members": ordered,
        # Catalogue symbols outside the list: requested, never expected. An empty list
        # records that none remain; a provider that keeps none submits the same bytes.
        **(
            {"supplementary": sorted(supplementary, key=lambda member: member["symbol"])}
            if supplementary is not None
            else {}
        ),
    }
