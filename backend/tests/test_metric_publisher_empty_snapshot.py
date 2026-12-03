"""The empty-snapshot count only sees runs that finished with zero records."""

from __future__ import annotations

import importlib.util
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from app.models.registry import DatasetRegistry, IngestionRun
from app.utils import uuid7

SCRIPT = Path(__file__).resolve().parents[2] / "infra" / "monitoring" / "publish_staging_metrics.py"


def _active_feed_query(monkeypatch: pytest.MonkeyPatch) -> str:
    spec = importlib.util.spec_from_file_location("publish_staging_metrics", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run = Mock(return_value=Mock(returncode=1, stdout=""))
    monkeypatch.setattr(module, "_run", run)
    module._active_feed_ingestion_metrics()
    script = run.call_args.args[0][-1]
    match = re.search(r'QUERY = text\("""(.*?)"""\)', script, re.S)
    assert match is not None
    return match.group(1)


def _run(*, status: str, total: int, completed: bool, rerun: bool = False) -> IngestionRun:
    started = datetime.now(timezone.utc) - timedelta(minutes=2)
    return IngestionRun(
        run_id=uuid7(),
        dataset_key="tw_equity_eod",
        source="finlab",
        is_rerun=rerun,
        status=status,
        started_at=started,
        completed_at=started + timedelta(seconds=1) if completed else None,
        raw_records=1,
        total_records=total,
        success_records=total,
    )


@pytest.mark.asyncio
async def test_a_run_still_normalizing_is_not_an_empty_snapshot(
    test_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = _active_feed_query(monkeypatch)
    test_session.add(
        DatasetRegistry(
            dataset_key="tw_equity_eod",
            name="TW equity EOD",
            asset_class="equity",
            market="TW",
            frequency="daily",
            is_active=True,
            config={},
        )
    )
    await test_session.flush()
    test_session.add_all(
        [
            # Normalization sets total_records only when it finishes.
            _run(status="processing", total=0, completed=False),
            _run(status="completed", total=0, completed=True),
            _run(status="completed", total=3, completed=True),
            _run(status="completed", total=0, completed=True, rerun=True),
        ]
    )
    await test_session.flush()

    row = (
        (
            await test_session.execute(
                text(query), {"datasets": ["tw_equity_eod"], "sources": ["finlab"]}
            )
        )
        .mappings()
        .one()
    )

    assert row["empty_snapshots"] == 1
