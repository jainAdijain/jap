"""The computers that finish puzzle jobs (PRD 1.43, A7).

Finish now opens a job's filled form in a visible browser on one of my computers. Each
computer runs the JAP helper (infra/scripts/finish.py), on macOS, Windows or Linux, and is
added in Settings: JAP makes a key for it, shows the key once, and keeps only its SHA-256.
The helper sends the key with every call to /api/helper (api/helper.py), over HTTPS, so the
computer needs no ssh, Docker or database access. A key can do three things only: take the
Finish now presses meant for its computer, fetch the form of a job it took, and report the
confirmation. Removing the computer ends the key at once.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Application, FinishHelper

KEY_PREFIX = "jap_fh_"
# A helper asks for work every few seconds (a long poll of up to 25 s); this covers one
# slow round trip, so a computer that went to sleep shows as not connected soon after.
CONNECTED = timedelta(seconds=45)
NAME_MAX = 60


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def connected(helper: FinishHelper) -> bool:
    seen = helper.last_seen_at
    return seen is not None and datetime.now(UTC) - seen < CONNECTED


async def add(session: AsyncSession, name: str) -> tuple[FinishHelper, str]:
    """A new computer and its key. The key is returned here once and never stored."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    helper = FinishHelper(name=name.strip()[:NAME_MAX], token_hash=key_hash(key))
    session.add(helper)
    await session.commit()
    await session.refresh(helper)
    return helper, key


async def all_helpers(session: AsyncSession) -> list[FinishHelper]:
    return list(await session.scalars(select(FinishHelper).order_by(FinishHelper.created_at)))


async def by_key(session: AsyncSession, key: str) -> FinishHelper | None:
    if not key.startswith(KEY_PREFIX):
        return None
    found = select(FinishHelper).where(FinishHelper.token_hash == key_hash(key))
    return await session.scalar(found)


async def remove(session: AsyncSession, helper_id: uuid.UUID) -> bool:
    helper = await session.get(FinishHelper, helper_id)
    if helper is None:
        return False
    # A press meant for it goes to any computer; an Applied row is frozen and keeps the id.
    await session.execute(
        update(Application)
        .where(Application.finish_helper_id == helper_id, Application.status != "applied")
        .values(finish_helper_id=None)
    )
    await session.delete(helper)
    await session.commit()
    return True


async def seen(session: AsyncSession, helper: FinishHelper, platform: str | None) -> None:
    helper.last_seen_at = datetime.now(UTC)
    if platform:
        helper.platform = platform[:20]
    await session.commit()
