"""Trading-day sets maintained by canonical row triggers."""

from datetime import date

from sqlalchemy import Computed, Date, String
from sqlalchemy.dialects.postgresql import DATEMULTIRANGE, MultiRange
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class LookupCoverage(Base):
    """One EOD instrument UUID or intraday symbol within its dataset."""

    __tablename__ = "lookup_coverage"

    dataset_key: Mapped[str] = mapped_column(String(50), primary_key=True)
    member: Mapped[str] = mapped_column(String(50), primary_key=True)
    days: Mapped[MultiRange[date]] = mapped_column(DATEMULTIRANGE)
    first_date: Mapped[date | None] = mapped_column(Date, Computed("lower(days)"))
    latest_date: Mapped[date | None] = mapped_column(Date, Computed("upper(days) - 1"))
