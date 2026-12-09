"""Normalizer for ``panel_table``: one panel table's recent dates."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timezone
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.models.registry import IngestionRun
from app.panel_dictionary import load_panel_dictionary
from app.schemas.ingress import PanelTablePayload
from app.services.dq.validators import DQIssueRecord
from app.services.normalize.base import BaseNormalizer, NormalizeResult
from app.services.object_storage import (
    CanonicalPublisher,
    ObjectIntegrityError,
    ObjectNotFoundError,
    RawObjectReader,
)
from app.utils.datetime_utils import ensure_utc

if TYPE_CHECKING:
    from app.schemas.ingress import PanelTableRow


@lru_cache(maxsize=1)
def raw_reader() -> RawObjectReader:
    return RawObjectReader()


@lru_cache(maxsize=1)
def canonical_publisher() -> CanonicalPublisher:
    return CanonicalPublisher()


class PanelTableContractNormalizer(BaseNormalizer):
    """Prove the delivered rows object and store the dates whose rows changed.

    The rows arrive already mapped to the table's dictionary layout, so nothing
    here is provider-specific.  A window is all or nothing: any rule its rows
    break leaves every stored date and its index untouched and ends the run
    with a DQ error.  A storage failure is not a data error and is raised for
    the queue to retry.
    """

    def map_fields(self, raw_data: dict) -> list[Any]:
        values = raw_data.get("data", [])
        return values if isinstance(values, list) else []

    async def _issue(
        self,
        result: NormalizeResult,
        run_id: UUID,
        *,
        issue_type: str,
        severity: str,
        description: str,
        data_date: date | None,
        raw_data: dict[str, Any],
    ) -> DQIssueRecord:
        issue = DQIssueRecord(
            issue_type=issue_type,
            severity=severity,
            description=description,
            trade_date=(
                datetime.combine(data_date, time.min, timezone.utc)
                if data_date is not None
                else None
            ),
            raw_data=raw_data,
        )
        await self.record_dq_issue(issue, run_id)
        result.dq_issues.append(issue)
        return issue

    async def _reject(
        self,
        result: NormalizeResult,
        run_id: UUID,
        rule: str,
        delivered: PanelTableRow | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        issue = await self._issue(
            result,
            run_id,
            issue_type="PANEL_TABLE_REJECTED",
            severity="error",
            description=f"Panel table rejected: {rule}",
            data_date=delivered.trade_date if delivered is not None else None,
            raw_data={
                "rule": rule,
                # ``symbol`` is the table: the daily plan's member.
                **({"symbol": delivered.symbol} if delivered is not None else {}),
                **(detail or {}),
            },
        )
        result.failed_records = 1
        result.error_message = issue.description

    async def _store(self, raw_payload: dict, run: IngestionRun, result: NormalizeResult) -> None:
        try:
            payload = PanelTablePayload.model_validate(raw_payload)
        except ValueError:
            await self._reject(result, run.run_id, "payload")
            return
        delivered = payload.data[0]
        table = load_panel_dictionary().table(delivered.symbol)
        if table is None or table.dataset_key != run.dataset_key:
            await self._reject(result, run.run_id, "table", delivered)
            return
        # The rows can only be proven against the mapping they were built with.
        if table.mapping_sha256() != delivered.mapping_sha256:
            await self._reject(result, run.run_id, "mapping", delivered)
            return

        # Parquet support is loaded only where a table is actually processed.
        from app.services import panel_partitions as store

        try:
            body = await asyncio.to_thread(
                raw_reader().read,
                delivered.rows_ref,
                sha256=delivered.rows_sha256,
                max_bytes=delivered.rows_bytes,
            )
        except (ObjectNotFoundError, ObjectIntegrityError) as exc:
            await self._reject(result, run.run_id, "rows_object", delivered, {"reason": str(exc)})
            return
        try:
            days = await asyncio.to_thread(
                store.read_window,
                body,
                table=table,
                days={day.data_date: day.row_count for day in delivered.days},
            )
        except store.RowsRejectedError as exc:
            await self._reject(result, run.run_id, exc.rule, delivered, exc.detail)
            return

        outcome = await store.store_window(
            self.db,
            canonical_publisher(),
            store.WindowDelivery(
                dataset_key=run.dataset_key,
                table=table,
                data_date=delivered.trade_date,
                source=str(self.dataset_config.get("_ingest_source") or run.source),
                source_raw_sha256=payload.batch.source_raw_sha256,
                source_rows_sha256=delivered.rows_sha256,
                fetched_at=ensure_utc(self.dataset_config["_ingest_fetched_at"]),
                published_at=delivered.source_published_at,
                run_id=run.run_id,
            ),
            days,
        )
        if outcome.data_date != "stale":
            result.success_records = 1
            return
        # Not an error and not a write: a newer publication of this date is already stored.
        result.precedence_rejected_records = 1
        await self._issue(
            result,
            run.run_id,
            issue_type="PANEL_TABLE_STALE",
            severity="warning",
            description="A newer publication of this data date is already stored",
            data_date=delivered.trade_date,
            raw_data={"symbol": delivered.symbol},
        )

    async def process(
        self, raw_payload: dict, run_id: UUID, *, commit: bool = True
    ) -> NormalizeResult:
        result = NormalizeResult(run_id=run_id, total_records=1)
        try:
            await self.update_run_status(run_id, "processing", 0, 0, 0)
            run = await self.db.get(IngestionRun, run_id)
            if run is None:
                raise RuntimeError("ingestion run disappeared during normalization")
            await self._store(raw_payload, run, result)
            await self.update_run_status(
                run_id,
                "completed" if result.failed_records == 0 else "completed_with_errors",
                result.total_records,
                result.success_records,
                result.failed_records,
                result.error_message,
            )
            if commit:
                await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return result
