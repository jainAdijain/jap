"""Finish yourself: puzzle (JAP-11, A6 to A8). The container side of the helper on the Mac.

A form with a picture puzzle (CAPTCHA) is never solved or worked around by JAP. JAP fills in
everything else and stops before Submit. infra/scripts/finish.py, on the Mac, asks this module
for the form, opens it filled in, in a visible browser, waits while I solve the puzzle and
press Submit, and reports the confirmation back here. It runs two ways:

- the JAP helper (`make ENV=live finish-helper`, PRD 1.42, A7) keeps one `watch` open and
  opens the form as soon as I press Finish now in the job panel, with no Terminal step;
- `make finish APP=<id>` opens one job's form from Terminal, as before.

    python -m pipeline.apply.finish list                 jobs waiting for me to finish them
    python -m pipeline.apply.finish export <id>          the form, answers and files, as JSON
    python -m pipeline.apply.finish done <id> [-]        I sent it: the job is Applied; with -,
                                                         the confirmation PNG, base64, on stdin
    python -m pipeline.apply.finish watch                one line per Finish now press, for
                                                         the helper, until the pipe closes

`export` prints answers, contact details and the resume itself (base64), so it is only ever
read by finish.py through a pipe, never shown or logged. The files travel in it because live
runs on the VM and the Mac has no copy of its data folder (README, Hosting).
"""

import asyncio
import base64
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from database.models import Application, Company, Listing, ResumeVersion
from database.session import get_sessionmaker
from functions.events import send
from pipeline.apply import flow


def _relative(path: str | None) -> str | None:
    if not path:
        return None
    try:
        return str(Path(path).relative_to(get_settings().jap_data_dir))
    except ValueError:
        return None


async def waiting(session: AsyncSession) -> list[dict[str, str]]:
    rows = await session.scalars(
        select(Application)
        .where(Application.status == "needs_input")
        .order_by(Application.created_at)
    )
    out = []
    for app in rows:
        if not flow.finish_only(app.pending_questions):
            continue
        listing = await session.get(Listing, app.listing_id)
        company = await session.get(Company, listing.company_id) if listing else None
        out.append(
            {
                "id": str(app.id),
                "company": company.name if company else "",
                "title": str((app.jd_snapshot or {}).get("title") or ""),
            }
        )
    return out


HEARTBEAT = "finish-helper.seen"  # touched by `watch` while the helper on the Mac is connected
BEAT_SECONDS = 2
ALIVE_SECONDS = 10  # an empty line this often, so a closed pipe ends `watch`
_wait = asyncio.sleep  # the pause between rounds of `watch` (a test stops it after one)


def heartbeat_file() -> Path:
    return Path(get_settings().jap_data_dir) / HEARTBEAT


def _beat() -> None:
    heartbeat_file().parent.mkdir(parents=True, exist_ok=True)
    heartbeat_file().touch()


def helper_seen() -> datetime | None:
    """When the helper on the Mac last checked for Finish now presses (A7), or None."""
    try:
        return datetime.fromtimestamp(heartbeat_file().stat().st_mtime, UTC)
    except OSError:
        return None


def _content(path: str | None) -> str | None:
    """A file for the form, base64, read here: the Mac has no copy of live's data folder."""
    if not path or _relative(path) is None:
        return None
    try:
        return base64.b64encode(Path(path).read_bytes()).decode()
    except OSError:
        return None


async def export(session: AsyncSession, app_id: str) -> dict[str, Any]:
    app = await session.get(Application, uuid.UUID(app_id))
    if app is None or app.status != "needs_input" or not flow.finish_only(app.pending_questions):
        raise SystemExit(f"{app_id} is not waiting for you to finish it")
    resume = await session.get(ResumeVersion, app.resume_version_id)
    files: dict[str, dict[str, str | None]] = {}
    for f in app.form_fields or []:
        if f.get("filled_from") == "resume" and resume is not None:
            files[f["key"]] = {
                "path": _relative(resume.file_path),
                "name": resume.original_name,
                "mime": resume.mime,
                "content": _content(resume.file_path),
            }
    if app.cover_letter_path:
        for f in flow.letter_fields(app):
            if f["type"] == "file":
                name = str((app.answers or {}).get(f["key"]) or "Cover-Letter.pdf")
                files[f["key"]] = {
                    "path": _relative(app.cover_letter_path),
                    "name": name,
                    "mime": "application/pdf",
                    "content": _content(app.cover_letter_path),
                }
    return {
        "id": str(app.id),
        "url": str((app.jd_snapshot or {}).get("apply_url") or ""),
        "fields": [
            {k: v for k, v in f.items() if k != "filled_from"} for f in app.form_fields or []
        ],
        "answers": {k: str(v) for k, v in (app.answers or {}).items()},
        "files": files,
    }


def save_shot(app_id: str, png_base64: str) -> str | None:
    """Keep the confirmation the helper saw, in this stack's own data folder."""
    try:
        png = base64.b64decode(png_base64, validate=True)
    except ValueError:
        return None
    if not png.startswith(b"\x89PNG"):
        return None
    folder = Path(get_settings().jap_data_dir) / "screenshots"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.UUID(app_id)}-finished.png"
    path.write_bytes(png)
    return str(path)


async def done(session: AsyncSession, app_id: str, screenshot: str | None) -> None:
    """`screenshot` is a path under the data folder (the older make finish), or None."""
    shot = str(Path(get_settings().jap_data_dir) / screenshot) if screenshot else None
    try:
        app = await flow.finished(session, app_id, shot)
    except flow.Stop as exc:
        raise SystemExit(str(exc)) from exc
    await send("application/answered", {"application_id": str(app.id)})
    await send("application/submitted", {"application_id": str(app.id)})


async def watch() -> None:
    """For the helper on the Mac (A7): touch the heartbeat every BEAT_SECONDS, and print one
    JSON line for each Finish now press it takes, with the job's company and title for the
    Mac's notification. An empty line every ALIVE_SECONDS means a closed pipe (the Mac went
    to sleep, the ssh dropped) ends this process instead of leaving it behind on the VM."""
    last_line = time.monotonic()
    while True:
        _beat()
        async with get_sessionmaker()() as session:
            ids = await flow.claim_finish(session)
            names = {j["id"]: j for j in await waiting(session)} if ids else {}
        lines = [
            json.dumps(
                {
                    "open": i,
                    "company": names.get(i, {}).get("company", ""),
                    "title": names.get(i, {}).get("title", ""),
                }
            )
            for i in ids
        ]
        if not lines and time.monotonic() - last_line >= ALIVE_SECONDS:
            lines = [""]
        try:
            for line in lines:
                print(line, flush=True)
        except BrokenPipeError:
            return
        if lines:
            last_line = time.monotonic()
        await _wait(BEAT_SECONDS)


async def _main(args: list[str]) -> None:
    async with get_sessionmaker()() as session:
        if args[:1] == ["list"]:
            print(json.dumps(await waiting(session)))
        elif args[:1] == ["export"] and len(args) == 2:
            print(json.dumps(await export(session, args[1]), ensure_ascii=False))
        elif len(args) == 3 and args[0] == "done" and args[2] == "-":
            shot = save_shot(args[1], sys.stdin.read().strip())
            await done(session, args[1], _relative(shot))
            print("Marked Applied.")
        elif args[:1] == ["done"] and len(args) in (2, 3):
            await done(session, args[1], args[2] if len(args) == 3 else None)
            print("Marked Applied.")
        elif args == ["watch"]:
            await watch()
        else:
            raise SystemExit(
                "usage: python -m pipeline.apply.finish list|export <id>|done <id> [-]|watch"
            )


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1:]))
