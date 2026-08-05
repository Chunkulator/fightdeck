"""Collision-safe short ID generation for every model - see app.models.models.short_id for why
everything uses a 6-char short ID instead of a UUID (nicer in a URL people actually share)."""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import short_id

MAX_ATTEMPTS = 5


async def generate_unique_short_id(db: AsyncSession, model) -> str:
    """A short_id() guaranteed not to already be in use by `model`. Collisions are astronomically
    rare (62^6 ~= 56.8 billion combinations) but retrying is cheap, so we check rather than assume."""
    for _ in range(MAX_ATTEMPTS):
        candidate = short_id()
        existing = await db.execute(select(model.id).where(model.id == candidate))
        if existing.scalar_one_or_none() is None:
            return candidate
    raise RuntimeError(f"Could not generate a unique short id for {model.__name__} after {MAX_ATTEMPTS} attempts")
