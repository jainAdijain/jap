from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, field_validator


class RunIn(BaseModel):
    """The Run dialog (T3): what to fetch, and Find only or Find and apply."""

    mode: Literal["find_only", "find_and_apply"] = "find_only"
    board_ids: list[UUID] | None = None  # None means every active board
    roles: list[str] | None = None  # None means every job; else only these roles' jobs

    @field_validator("roles")
    @classmethod
    def _roles(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        kept = list(dict.fromkeys(r.strip() for r in v if r.strip()))
        return kept or None


class RunOut(BaseModel):
    id: UUID
    trigger: str
    mode: str
    status: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    scope: dict[str, Any] = {}
    counts: dict[str, Any]
    error: str | None
    # Postings still waiting for extraction; the UI keeps polling while this is above 0.
    extracting: int = 0


class Reading(BaseModel):
    """How far the AI reader has got with the job descriptions (R9)."""

    reader: str = "agent"  # agent (the outside AI reader) or api (JAP's own model call)
    to_read: int = 0  # still to be read: open, followed, in my roles when only those are read
    read: int = 0  # read since the newest search started
    skipped: int = 0  # unread but never given to the reader: outside my roles (R3)
    active: bool = False  # the reader exported or imported a batch in the last 20 minutes
    last_read_at: datetime | None = None  # its newest export or import


class Today(BaseModel):
    """The search line's numbers about my job hunt (U6, R9 from 1.45)."""

    new_for_you: int = 0  # listed jobs (my roles and places, F3) first found today
    ready: int = 0  # Ready for review
    needs_input: int = 0  # Needs input
    applied_today: int = 0
    applied_week: int = 0  # the last 7 days, today included
    daily_cap: int = 20
    next_search_at: datetime | None = None  # the next Daily run; None when it is off


class RunState(BaseModel):
    """The last run line (U6) and what is going now: the run in progress and the one queued
    behind it (T4 allows one of each)."""

    last: RunOut | None  # the newest finished run
    active: RunOut | None
    queued: RunOut | None
    reading: Reading = Reading()
    today: Today = Today()
