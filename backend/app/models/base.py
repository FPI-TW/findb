"""
SQLAlchemy base configuration and database connection.
"""

import logging
from pathlib import Path

from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings
from app.db_engine import create_app_engine

settings = get_settings()
logger = logging.getLogger(__name__)

DB_INIT_COMMAND = "docker compose run --rm app uv run alembic upgrade head"
ALEMBIC_UPGRADE_COMMAND = "uv run alembic upgrade head"

# Naming convention for constraints
convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=convention)


class Base(DeclarativeBase):
    """Base class for all database models."""

    metadata = metadata


# Create async engine
engine = create_app_engine(
    settings.DATABASE_URL,
    application_name=f"findb-{settings.APP_ROLE}",
    echo=settings.DEBUG,
    pool_size=settings.DATABASE_POOL_SIZE,
    max_overflow=settings.DATABASE_MAX_OVERFLOW,
)

# Session factory
async_session_maker = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def init_db():
    """Validate database migration state before serving traffic."""
    expected_heads = _expected_alembic_heads()
    async with engine.connect() as conn:
        current_heads = await conn.run_sync(_current_db_heads)

    if not current_heads:
        message = (
            "Database is not initialized: no Alembic revision stamp was found. "
            f"Run `{ALEMBIC_UPGRADE_COMMAND}` before starting the app. "
            f"For local Docker, run `{DB_INIT_COMMAND}`."
        )
        logger.warning(message)
        raise RuntimeError(message)

    async with engine.connect() as conn:
        await _verify_required_objects(conn)

    if set(current_heads) != set(expected_heads):
        message = (
            "Database schema version mismatch: "
            f"current={','.join(current_heads)} expected={','.join(expected_heads)}. "
            f"Run `{ALEMBIC_UPGRADE_COMMAND}`."
        )
        logger.warning(message)
        raise RuntimeError(message)


def _expected_alembic_heads() -> tuple[str, ...]:
    backend_root = Path(__file__).resolve().parents[2]
    alembic_config = AlembicConfig(str(backend_root / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(backend_root / "migrations"))
    script_dir = ScriptDirectory.from_config(alembic_config)
    heads = tuple(script_dir.get_heads())
    if not heads:
        raise RuntimeError("Alembic head revision is not configured.")
    return heads


def _current_db_heads(connection: Connection) -> tuple[str, ...]:
    context = MigrationContext.configure(connection)
    return tuple(context.get_current_heads())


async def _verify_required_objects(conn) -> None:
    required_objects = (
        "public.dataset_registry",
        "public.instruments",
        "public.lookup_coverage",
        "raw.market_payload",
        "public.futures_contract_eod",
        "public.universe_release",
        "public.universe_member",
        "public.daily_delivery_plan",
        "public.daily_delivery_plan_summary",
        "public.daily_execution_decision",
        "public.daily_delivery_part",
        "public.daily_delivery_member",
        "public.full_market_environment",
        "public.full_market_enrollment",
        "public.full_market_admission",
        "public.full_market_admission_feed",
        "public.full_market_dataset_state",
        "public.provider_work",
        "public.provider_work_attempt",
        "public.provider_work_owner",
        "public.provider_work_prepared",
        "public.provider_work_receipt",
        "public.provider_work_calendar_closure",
        "public.shioaji_member_repair",
        "public.shioaji_repair_ack",
        "public.intraday_partition",
        "public.panel_partition",
        "public.intraday_download_usage",
    )
    for relation in required_objects:
        exists = await conn.scalar(
            text("SELECT to_regclass(:relation) IS NOT NULL"), {"relation": relation}
        )
        if not exists:
            message = (
                f"Missing required relation '{relation}'. "
                "Database schema is incomplete. "
                f"Ensure bootstrap migrations are applied with `{ALEMBIC_UPGRADE_COMMAND}`. "
                f"For local Docker, run `{DB_INIT_COMMAND}`."
            )
            logger.warning(message)
            raise RuntimeError(message)
