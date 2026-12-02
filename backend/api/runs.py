"""Runs (T3 to T5, U6): the Run dialog, the last run line and the run log."""

from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter
from sqlalchemy import Integer, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.errors import ApiError
from api.listings import listed
from config import get_settings
from database.models import Application, Listing, LogEvent, Posting, Profile, Run, WatchedBoard
from database.session import Session
from functions.events import send
from pipeline.claude_reader import unread_order
from pipeline.runs import queue_run
from schemas.run import Reading, RunIn, RunOut, RunState, Today

router = APIRouter(prefix="/runs", tags=["runs"])


async def extracting(session: AsyncSession) -> int:
    """Postings not yet read: open ones of companies I follow (I13), in my roles or not."""
    count = await session.scalar(
        select(func.count())
        .select_from(Posting)
        .join(WatchedBoard, WatchedBoard.id == Posting.watched_board_id)
        .where(
            WatchedBoard.active,
            Posting.state == "open",
            Posting.extracted_hash.is_distinct_from(Posting.description_hash),
        )
    )
    return int(count or 0)


# The AI reader counts as reading while one of its exports or imports is this recent: a batch
# of 10 takes under a minute, and a session may take up to 20 (JAP_AGENT_TIMEOUT_MIN).
READER_QUIET = timedelta(minutes=20)


async def reading(session: AsyncSession, since: datetime | None) -> Reading:
    """How far the AI reader has got (R9): what it is to read now, what it has read since
    the last search started, and whether it is reading at this moment. Postings outside my
    roles are counted apart (skipped), as the reader is never given them (R3)."""
    if get_settings().jap_reader != "agent":
        # JAP's own model reads every posting as the search finds it (I3).
        left = await extracting(session)
        return Reading(reader="api", to_read=left, active=left > 0)
    unread = await unread_order(session)
    to_read = len(unread.order)
    reader_doors = (
        LogEvent.event.in_(("agent.export", "agent.import")),
        LogEvent.fields["job"].astext == "reader",
    )
    last_at = await session.scalar(select(func.max(LogEvent.created_at)).where(*reader_doors))
    read = 0
    if since is not None:
        saved = func.coalesce(LogEvent.fields["saved"].astext.cast(Integer), 0)
        pairs = func.coalesce(LogEvent.fields["merged"].astext.cast(Integer), 0) + func.coalesce(
            LogEvent.fields["kept_apart"].astext.cast(Integer), 0
        )
        read = int(
            await session.scalar(
                select(func.coalesce(func.sum(saved - pairs), 0)).where(
                    LogEvent.event == "agent.import",
                    LogEvent.fields["job"].astext == "reader",
                    LogEvent.created_at >= since,
                )
            )
            or 0
        )
    now = datetime.now(UTC)
    active = to_read > 0 and last_at is not None and now - _aware(last_at) < READER_QUIET
    return Reading(
        to_read=to_read,
        read=max(read, 0),
        skipped=len(unread.heads) - to_read,
        active=active,
        last_read_at=last_at,
    )


async def to_read(session: AsyncSession) -> int:
    return (await reading(session, None)).to_read


def next_daily(now: datetime, at: time, last: datetime | None) -> datetime:
    """When the Daily run fires next (T5): today at its time unless that has passed or it
    already ran today, else tomorrow. now is in JAP_TZ."""
    when = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    if when <= now or (last is not None and last.astimezone(now.tzinfo) >= when):
        when += timedelta(days=1)
    return when


async def today(session: AsyncSession) -> Today:
    """The numbers about my job hunt the search line shows (R9 from 1.45): new jobs for me,
    what waits on me, what was sent against the daily cap, and when JAP looks again."""
    tz = ZoneInfo(get_settings().jap_tz)
    now = datetime.now(tz)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    profile = await session.scalar(select(Profile))
    new_for_you = await session.scalar(
        select(func.count())
        .select_from(Listing)
        .where(*listed(), Listing.status != "closed", Listing.created_at >= midnight)
    )
    waiting = dict(
        (
            await session.execute(
                select(Listing.status, func.count())
                .where(*listed(), Listing.status.in_(("ready_for_review", "needs_input")))
                .group_by(Listing.status)
            )
        ).all()
    )

    async def applied(since: datetime) -> int:
        n = await session.scalar(
            select(func.count())
            .select_from(Application)
            .where(Application.status == "applied", Application.submitted_at >= since)
        )
        return int(n or 0)

    return Today(
        new_for_you=int(new_for_you or 0),
        ready=int(waiting.get("ready_for_review", 0)),
        needs_input=int(waiting.get("needs_input", 0)),
        applied_today=await applied(midnight),
        applied_week=await applied(midnight - timedelta(days=6)),
        daily_cap=profile.daily_cap if profile else 20,
        next_search_at=next_daily(now, profile.daily_run_at, profile.daily_run_last_at)
        if profile is not None and profile.daily_run
        else None,
    )


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def to_out(run: Run, pending: int = 0) -> RunOut:
    return RunOut(
        id=run.id,
        trigger=run.trigger,
        mode=run.mode,
        status=run.status,
        created_at=run.created_at,
        started_at=run.started_at,
        ended_at=run.ended_at,
        scope=run.scope or {},
        counts=run.counts or {},
        error=run.error,
        extracting=pending,
    )


async def request_run(
    session: AsyncSession,
    trigger: str,
    mode: str = "find_only",
    scope: dict[str, Any] | None = None,
) -> Run:
    """Queue a run (or join the one already queued, T4) and send its event if it is new."""
    run, created = await queue_run(session, trigger, mode, scope)
    if created:
        await send("run/requested", {"run_id": str(run.id)})
    return run


@router.post("", response_model=RunOut, status_code=202)
async def start(body: RunIn, session: Session) -> RunOut:
    scope: dict[str, Any] = {}
    if body.board_ids:
        scope["board_ids"] = [str(b) for b in body.board_ids]
    if body.roles:
        scope["roles"] = body.roles
    run = await request_run(session, "manual", body.mode, scope)
    return to_out(run, await to_read(session))


@router.get("/state", response_model=RunState)
async def state(session: Session) -> RunState:
    """The last run line (U6) plus the run going now and the one waiting behind it."""

    async def newest(*statuses: str) -> Run | None:
        query = select(Run).where(Run.status.in_(statuses))
        return await session.scalar(query.order_by(Run.created_at.desc()).limit(1))

    last, active, queued = (
        await newest("succeeded", "failed"),
        await newest("running"),
        await newest("queued"),
    )
    newest_search = active or last
    since = newest_search.started_at or newest_search.created_at if newest_search else None
    progress = await reading(session, since)
    # extracting is what the reader is still to read, so the UI stops polling when it is
    # done even while postings outside my roles stay unread (R3, R9).
    pending = progress.to_read
    return RunState(
        last=to_out(last, pending) if last else None,
        active=to_out(active, pending) if active else None,
        queued=to_out(queued) if queued else None,
        reading=progress,
        today=await today(session),
    )


@router.get("/latest", response_model=RunOut | None)
async def latest(session: Session) -> RunOut | None:
    run = await session.scalar(select(Run).order_by(Run.created_at.desc()).limit(1))
    return to_out(run, await to_read(session)) if run else None


@router.get("", response_model=list[RunOut])
async def run_log(session: Session) -> list[RunOut]:
    rows = await session.scalars(select(Run).order_by(Run.created_at.desc()).limit(50))
    return [to_out(r) for r in rows]


@router.get("/{run_id}", response_model=RunOut)
async def one(run_id: str, session: Session) -> RunOut:
    run = await session.get(Run, run_id)
    if run is None:
        raise ApiError(404, "not_found", "No such run")
    return to_out(run)
