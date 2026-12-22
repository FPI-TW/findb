"""Field dictionary of the daily panel tables delivered as ``panel_table``.

``backend/configs/panel_dictionary.v1.json`` names every table a panel dataset
stores and every field of it: which provider key it comes from, its Arrow type
and its unit.  The same document is the member list of the datasets' daily
plans, the mapping a producer applies, the layout the normalizer proves and the
text Serve publishes, so a table is added by changing the dictionary alone.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

DICTIONARY_PATH = Path(__file__).resolve().parents[1] / "configs" / "panel_dictionary.v1.json"

# A table is one segment of a canonical object key and a daily-plan member.
PANEL_TABLE_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
PANEL_FIELD_PATTERN = r"^[a-z][a-z0-9_]{0,62}$"

PanelValueType = Literal[
    "int64",
    "double",
    "string",
    "bool",
    "date32[day]",
    "timestamp[us, tz=UTC]",
]
PanelUnit = Literal[
    "lot",
    "share",
    "twd",
    # The security's trading currency: renminbi for TWSE classes whose code ends
    # in K, New Taiwan dollars otherwise.  A field carries one unit for every row.
    "quote_currency",
    "thousand_twd",
    "percent",
    "ratio",
    "count",
    "contract",
    "point",
    "minute",
    "year",
    "text",
    "flag",
    "date",
    "time",
    # The series label names the unit, for a series table whose rows differ in unit.
    "by_label",
]


class PanelColumn(NamedTuple):
    """One column of a rows object; ``type`` is the Arrow type as pyarrow prints it."""

    name: str
    type: str
    nullable: bool
    description: str


# Every rows object starts with these columns, whatever the table.
LEADING_COLUMNS: tuple[PanelColumn, ...] = (
    PanelColumn("data_date", "date32[day]", False, "date the values are for, exchange-local"),
    PanelColumn("symbol", "string", False, "security code, or series name for a series table"),
    PanelColumn("source_label", "string", False, "the provider's own column label"),
)
_LEADING_NAMES = frozenset(column.name for column in LEADING_COLUMNS)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class PanelField(_Strict):
    """One value column of a table, mapped from one provider key."""

    field: str = Field(pattern=PANEL_FIELD_PATTERN)
    source_key: str = Field(min_length=1, max_length=200)
    type: PanelValueType
    unit: PanelUnit
    # ``recent``: the provider publishes a differential of the latest index
    # dates for this key; ``full``: only the whole history is published.
    differential: Literal["recent", "full"]
    description_en: str = Field(min_length=1, max_length=500)
    description_zh: str = Field(min_length=1, max_length=500)


class PanelTable(_Strict):
    """One provider table: a daily-plan member and a set of canonical objects."""

    table: str = Field(pattern=PANEL_TABLE_PATTERN)
    dataset_key: str = Field(min_length=1, max_length=50, pattern=r"^[a-z0-9_]+$")
    provider: str = Field(min_length=1, max_length=50, pattern=r"^[a-z0-9_]+$")
    # ``security``: each provider column is one security; ``series``: a named series.
    column_kind: Literal["security", "series"]
    # ``code_name`` labels read "<code> <name>" and can repeat a code after a rename.
    label_format: Literal["code", "code_name"]
    non_trading_days: bool
    # Some trade dates have no row at all, and the provider publishes nothing for
    # them; the producer delivers such a date without rows once the provider has
    # checked it for the last time.  It decides when a date is delivered, not
    # what a value is, so it is not part of the mapping fingerprint.
    sparse_days: bool = False
    name_en: str = Field(min_length=1, max_length=200)
    name_zh: str = Field(min_length=1, max_length=200)
    fields: tuple[PanelField, ...] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_fields(self) -> "PanelTable":
        names = [field.field for field in self.fields]
        if len(names) != len(set(names)):
            raise ValueError(f"{self.table}: field names must be unique")
        if _LEADING_NAMES & set(names):
            raise ValueError(f"{self.table}: a field cannot reuse a leading column name")
        keys = [field.source_key for field in self.fields]
        if len(keys) != len(set(keys)):
            raise ValueError(f"{self.table}: source keys must be unique")
        if self.column_kind == "series" and self.label_format != "code":
            raise ValueError(f"{self.table}: a series table keeps its labels as they are")
        return self

    def row_layout(self) -> tuple[PanelColumn, ...]:
        """Columns of this table's rows object, in order; every value may be null."""
        return LEADING_COLUMNS + tuple(
            PanelColumn(field.field, field.type, True, field.description_en)
            for field in self.fields
        )

    def mapping_sha256(self) -> str:
        """Identity of everything that decides a delivered value.

        Two producers with the same fingerprint read the same provider keys,
        parse column labels the same way and write the same columns in the
        same units.  Names and descriptions shown to readers are not part of it.
        """
        mapping = {
            "provider": self.provider,
            "column_kind": self.column_kind,
            "label_format": self.label_format,
            "non_trading_days": self.non_trading_days,
            "fields": [
                [field.field, field.source_key, field.type, field.unit] for field in self.fields
            ],
        }
        return hashlib.sha256(
            json.dumps(mapping, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            )
        ).hexdigest()

    def layout_sha256(self) -> str:
        """Identity of the columns the store holds, whatever they were mapped from."""
        layout = [[column.name, column.type, column.nullable] for column in self.row_layout()]
        return hashlib.sha256(
            json.dumps(layout, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


class PanelDictionary(_Strict):
    """Every panel table, by name."""

    schema_version: Literal[1]
    tables: tuple[PanelTable, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_tables(self) -> "PanelDictionary":
        names = [table.table for table in self.tables]
        if len(names) != len(set(names)):
            raise ValueError("table names must be unique")
        return self

    def table(self, name: str) -> PanelTable | None:
        return next((table for table in self.tables if table.table == name), None)

    def tables_for(self, dataset_key: str) -> tuple[PanelTable, ...]:
        """The dataset's tables, i.e. the members of its daily plan."""
        return tuple(table for table in self.tables if table.dataset_key == dataset_key)

    def artifact(self) -> dict[str, Any]:
        """The published form: the dictionary plus each table's derived layout."""
        return {
            "artifact": "panel_dictionary",
            "version": self.schema_version,
            "rows_format": "parquet",
            "tables": [
                {
                    **table.model_dump(mode="json"),
                    "mapping_sha256": table.mapping_sha256(),
                    "layout_sha256": table.layout_sha256(),
                    "columns": [column._asdict() for column in table.row_layout()],
                }
                for table in self.tables
            ],
        }


def parse_panel_dictionary(document: Any) -> PanelDictionary:
    return PanelDictionary.model_validate(document)


@lru_cache(maxsize=1)
def load_panel_dictionary() -> PanelDictionary:
    """The dictionary shipped with this image; a malformed one fails closed."""
    return parse_panel_dictionary(json.loads(DICTIONARY_PATH.read_text(encoding="utf-8")))
