"""API key issuing and lookup helpers."""

from datetime import datetime
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.registry import APIKey
from app.utils import utc_now, uuid7

LOOKUP_KEY_NAME = "dashboard-lookup"
LOOKUP_EXPORT_PAGE_SIZE = 1000


def hash_api_key(api_key: str) -> str:
    return sha256(api_key.encode("utf-8")).hexdigest()


async def find_active_api_key(db: AsyncSession, api_key: str) -> APIKey | None:
    key_hash = hash_api_key(api_key)
    result = await db.execute(
        select(APIKey).where(APIKey.key_hash == key_hash, APIKey.revoked_at.is_(None))
    )
    row = result.scalar_one_or_none()
    if (
        row is None
        or not compare_digest(row.key_hash, key_hash)
        or (row.expires_at is not None and row.expires_at <= utc_now())
    ):
        return None
    return row


async def has_active_admin_keys(db: AsyncSession) -> bool:
    now = utc_now()
    result = await db.execute(
        select(APIKey.key_id)
        .where(
            APIKey.kind == "admin",
            APIKey.revoked_at.is_(None),
            (APIKey.expires_at.is_(None) | (APIKey.expires_at > now)),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def create_api_key(
    db: AsyncSession,
    *,
    owner: str,
    tier: str,
    scopes: list[str],
    rate_limit_requests: int,
    rate_limit_window: int,
    page_size_limit: int,
    intraday_download_daily_limit: int = 5000,
    kind: str = "serve",
    name: str | None = None,
    description: str | None = None,
    role: str | None = None,
    expires_at: datetime | None = None,
    rotated_from_id: UUID | None = None,
    commit: bool = True,
) -> tuple[APIKey, str]:
    prefix = "findb_adm_" if kind == "admin" else "findb_srv_"
    plaintext = f"{prefix}{token_urlsafe(32)}"
    key_hash = hash_api_key(plaintext)
    row = APIKey(
        key_id=uuid7(),
        key_hash=key_hash,
        fingerprint=key_hash[:16],
        kind=kind,
        name=name,
        owner=owner,
        description=description,
        role=role if kind == "admin" else None,
        tier=tier,
        scopes=scopes,
        rate_limit_requests=rate_limit_requests,
        rate_limit_window=rate_limit_window,
        page_size_limit=page_size_limit,
        intraday_download_daily_limit=intraday_download_daily_limit,
        usage_count=0,
        created_at=utc_now(),
        expires_at=expires_at,
        rotated_from_id=rotated_from_id,
    )
    db.add(row)
    if commit:
        await db.commit()
        await db.refresh(row)
    else:
        await db.flush()
    return row, plaintext


async def list_api_keys(db: AsyncSession) -> list[APIKey]:
    result = await db.execute(
        select(APIKey).where(APIKey.kind == "serve").order_by(APIKey.created_at.desc())
    )
    return list(result.scalars().all())


async def revoke_api_key(db: AsyncSession, key_id: UUID, *, commit: bool = True) -> APIKey | None:
    row = await db.get(APIKey, key_id)
    if row is None:
        return None
    if row.revoked_at is None:
        row.revoked_at = utc_now()
        if commit:
            await db.commit()
            await db.refresh(row)
        else:
            await db.flush()
    return row


API_KEY_LIMIT_FIELDS = (
    "rate_limit_requests",
    "rate_limit_window",
    "page_size_limit",
    "intraday_download_daily_limit",
)


async def update_api_key_limits(
    db: AsyncSession, row: APIKey, limits: dict[str, int], *, commit: bool = True
) -> dict[str, dict[str, int]]:
    """Set the given limits on ``row`` in place and return what changed as before/after."""
    changes: dict[str, dict[str, int]] = {}
    for field, value in limits.items():
        if field not in API_KEY_LIMIT_FIELDS:
            raise ValueError(f"{field} is not an API key limit")
        before = getattr(row, field)
        if before != value:
            setattr(row, field, value)
            changes[field] = {"before": before, "after": value}
    if commit:
        await db.commit()
        await db.refresh(row)
    else:
        await db.flush()
    return changes


async def rotate_api_key(
    db: AsyncSession, row: APIKey, *, commit: bool = True
) -> tuple[APIKey, str]:
    return await create_api_key(
        db,
        owner=row.owner,
        tier=row.tier,
        scopes=list(row.scopes),
        rate_limit_requests=row.rate_limit_requests,
        rate_limit_window=row.rate_limit_window,
        page_size_limit=row.page_size_limit,
        intraday_download_daily_limit=row.intraday_download_daily_limit,
        kind=row.kind,
        name=row.name,
        description=row.description,
        role=row.role,
        expires_at=None,
        rotated_from_id=row.key_id,
        commit=commit,
    )
