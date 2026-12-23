"""Explicit whole-scope outcomes for EOD v2; gaps never become no-data proof."""

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class EODRawEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str = Field(min_length=1, max_length=2048, pattern=r"^r2://[0-9a-f]{32}/")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def content_addressed(self) -> "EODRawEvidence":
        # JSON provider responses, an exchange report kept gzip compressed, or FMP's
        # whole-market end-of-day CSV kept gzip compressed (#852).
        if any(value in self.ref for value in ("?", "#", "@", "%", "\\", "/../")) or not any(
            self.ref.endswith(f"/{self.sha256}.{extension}")
            for extension in ("json", "htm.gz", "csv.gz")
        ):
            raise ValueError("EOD evidence must identify immutable raw content")
        return self


class EODMemberResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    member_key: str = Field(min_length=1, max_length=150)
    outcome: Literal["data", "no_data", "invalid", "missing", "mapping_gap"]
    raw: EODRawEvidence | None = None
    # ``split_unverified`` and ``price_jump``: the bar failed a US equity split check
    # (#606); each needs the matching DQ error of the member's run.
    reason: (
        Literal["row_structure_invalid", "no_source_row", "split_unverified", "price_jump"] | None
    ) = None


class EODCompletionEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[2]
    # Every contract in ``eod_completion.MEMBER_COMPLETION_SCHEMAS``; an exchange's
    # institutional table is its board's one member of the day, a corporate action
    # calendar table its own, an intraday partition one member's day of bars or ticks.
    schema_id: Literal[
        "market_eod",
        "exchange_daily_quote",
        "institutional_flow_summary",
        "institutional_flow_stock",
        "corporate_action_calendar",
        "intraday_partition",
    ]
    # FactSet delivers EOD v2; Full release cohorts deliver their feed contract (v1).
    schema_version: Literal[1, 2]
    trade_date: date
    members: list[EODMemberResult] = Field(min_length=1, max_length=10000)
    item_id: UUID | None = None
    request_id: UUID | None = None

    @model_validator(mode="after")
    def unique_members(self) -> "EODCompletionEvidence":
        keys = [row.member_key for row in self.members]
        if len(set(keys)) != len(keys):
            raise ValueError("EOD completion members must be unique")
        return self
