"""Serve reads of US equity splits and dividends (公司行動).

Read only: events are served as the provider's calendar listed them, with the
amounts announced at the time. An event that left the calendar is kept and marked
withdrawn; it is served only when asked for.
"""

from __future__ import annotations

from datetime import date
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import CorporateAction, Instrument
from app.schemas.serve import (
    CorporateActionListResponse,
    CorporateActionResponse,
    CorporateActionSubtypeValue,
    CorporateActionTypeValue,
    CursorPaginationInfo,
    SortDirection,
)
from app.services.serve import (
    _date_text,
    _decode_cursor,
    _encode_cursor,
    _instrument_summary,
    _match_selectors,
    _require_matched,
    _validate_dates,
    active_corporate_action_datasets,
)
from app.services.serve_errors import serve_error
from app.services.serve_selectors import parse_selectors

_PAIRS = {("US", "equity")}
_CURSOR_KIND = "corporate_actions"


async def list_corporate_actions(
    db: AsyncSession,
    *,
    instruments_raw: str | None,
    action_type: CorporateActionTypeValue | None,
    start_date: date | None,
    action_subtype: CorporateActionSubtypeValue | None = None,
    end_date: date | None,
    include_withdrawn: bool,
    order: SortDirection,
    cursor: str | None,
    page_size: int,
) -> CorporateActionListResponse:
    """Chosen instruments' events, or every event of an ex-date range."""
    scopes = await active_corporate_action_datasets(db)
    if not scopes:
        raise serve_error(422, "DATASET_NOT_AVAILABLE", "Corporate actions are not active")
    if instruments_raw is None and (start_date is None or end_date is None):
        raise serve_error(
            422,
            "QUERY_SCOPE_REQUIRED",
            "Give instruments, or start_date and end_date for every event between them",
        )
    _validate_dates(start_date, end_date)
    instrument_ids: list[str] | None = None
    if instruments_raw is not None:
        selectors = parse_selectors(instruments_raw, param="instruments", allow_uuid=True)
        matched = _require_matched(
            await _match_selectors(db, selectors, _PAIRS), "Corporate actions"
        )
        instrument_ids = sorted({str(instrument.instrument_id) for instrument in matched})
    sources = sorted({scope.source for scope in scopes})
    scope = {
        "instruments": instrument_ids,
        "action_type": action_type,
        "start_date": _date_text(start_date),
        "end_date": _date_text(end_date),
        "include_withdrawn": include_withdrawn,
        "order": order,
    }
    if action_subtype is not None:
        # Only when given, so cursors issued before the filter existed stay valid.
        scope["action_subtype"] = action_subtype
    query = (
        select(CorporateAction, Instrument)
        .join(Instrument, Instrument.instrument_id == CorporateAction.instrument_id)
        .where(
            CorporateAction.source.in_(sources),
            CorporateAction.ex_date.is_not(None),
            Instrument.market == "US",
            Instrument.asset_class == "equity",
        )
    )
    if instrument_ids is not None:
        query = query.where(CorporateAction.instrument_id.in_([UUID(i) for i in instrument_ids]))
    if action_type is not None:
        query = query.where(CorporateAction.action_type == action_type)
    if action_subtype is not None:
        query = query.where(CorporateAction.action_subtype == action_subtype)
    if start_date is not None:
        query = query.where(CorporateAction.ex_date >= start_date)
    if end_date is not None:
        query = query.where(CorporateAction.ex_date <= end_date)
    if not include_withdrawn:
        query = query.where(CorporateAction.withdrawn_at.is_(None))
    ascending = order == "asc"
    if cursor:
        payload = _decode_cursor(cursor)
        if (
            set(payload) != {"v", "kind", "scope", "last"}
            or payload.get("v") != 1
            or payload.get("kind") != _CURSOR_KIND
            or payload.get("scope") != scope
        ):
            raise serve_error(422, "INVALID_CURSOR", "Cursor does not match this query")
        try:
            last = payload["last"]
            last_date = date.fromisoformat(last["ex_date"])
            last_symbol, last_type = str(last["symbol"]), str(last["action_type"])
            last_id = UUID(str(last["action_id"]))
        except (KeyError, TypeError, ValueError):
            raise serve_error(422, "INVALID_CURSOR", "Cursor is invalid") from None
        later_date = (
            CorporateAction.ex_date > last_date
            if ascending
            else CorporateAction.ex_date < last_date
        )
        query = query.where(
            or_(
                later_date,
                and_(
                    CorporateAction.ex_date == last_date,
                    or_(
                        Instrument.symbol > last_symbol,
                        and_(
                            Instrument.symbol == last_symbol,
                            or_(
                                CorporateAction.action_type > last_type,
                                and_(
                                    CorporateAction.action_type == last_type,
                                    CorporateAction.action_id > last_id,
                                ),
                            ),
                        ),
                    ),
                ),
            )
        )
    date_order = CorporateAction.ex_date.asc() if ascending else CorporateAction.ex_date.desc()
    query = query.order_by(
        date_order, Instrument.symbol, CorporateAction.action_type, CorporateAction.action_id
    )
    rows = (await db.execute(query.limit(page_size + 1))).all()
    next_cursor = None
    if len(rows) > page_size:
        tail, instrument = rows[page_size - 1]
        next_cursor = _encode_cursor(
            {
                "v": 1,
                "kind": _CURSOR_KIND,
                "scope": scope,
                "last": {
                    "ex_date": cast(date, tail.ex_date).isoformat(),
                    "symbol": instrument.symbol,
                    "action_type": tail.action_type,
                    "action_id": str(tail.action_id),
                },
            }
        )
        rows = rows[:page_size]
    return CorporateActionListResponse(
        data=[CorporateActionResponse(**_fields(row, instrument)) for row, instrument in rows],
        pagination=CursorPaginationInfo(page_size=page_size, next_cursor=next_cursor),
    )


def _fields(row: CorporateAction, instrument: Instrument) -> dict[str, Any]:
    extra = row.extra or {}
    frequency = extra.get("frequency") if row.action_type != "split" else None
    return {
        "action_id": row.action_id,
        "instrument": _instrument_summary(instrument),
        "action_type": cast(CorporateActionTypeValue, row.action_type),
        "action_subtype": cast(CorporateActionSubtypeValue | None, row.action_subtype),
        "ex_date": row.ex_date,
        "record_date": row.record_date,
        "pay_date": row.pay_date,
        "declaration_date": row.declaration_date,
        "split_numerator": row.split_numerator,
        "split_denominator": row.split_denominator,
        "ratio": row.ratio if row.action_type == "split" else None,
        "cash_amount": row.cash_amount,
        "currency": row.currency,
        "frequency": frequency if isinstance(frequency, str) else None,
        "source": row.source or "",
        "first_seen_at": row.first_seen_at,
        "asof_ts": row.asof_ts,
        "withdrawn_at": row.withdrawn_at,
    }


__all__ = ["list_corporate_actions"]
