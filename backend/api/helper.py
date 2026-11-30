"""What a computer's JAP helper calls (A7, PRD 1.43), with its own key instead of a session.

infra/scripts/finish.py, on any of my computers (macOS, Windows or Linux), sends
`Authorization: Bearer <key>` (api/finish_helpers.py makes the key). A key can only:

- GET /api/helper/me: which computer this key is, for the helper's setup and status;
- POST /api/helper/poll: wait up to POLL_SECONDS for a Finish now press meant for this
  computer (or for any computer), take it, and say which jobs to open;
- GET /api/helper/applications/{id}/form: the form, answers and files of a job this
  computer took, never another one;
- POST /api/helper/applications/{id}/done: the confirmation it saw, so the job is Applied.

These are the only routes besides health and sign-in that a session does not guard (AGENTS.md).
"""

import asyncio
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header

from api.errors import ApiError
from config import get_settings
from database.models import Application, FinishHelper
from database.session import Session
from functions.events import send
from pipeline.apply import flow, helpers
from pipeline.apply.finish import NotWaiting, export, save_shot, waiting
from schemas.application import HelperDoneIn, HelperJob, HelperPoll

router = APIRouter(prefix="/helper", tags=["helper"])

POLL_SECONDS = 25  # under the tunnel's 100 s limit, and short enough to show "connected"
STEP_SECONDS = 1.0
_wait = asyncio.sleep  # the pause between checks of a poll (a test makes it instant)


async def current_helper(
    session: Session, authorization: Annotated[str | None, Header()] = None
) -> FinishHelper:
    scheme, _, key = (authorization or "").partition(" ")
    helper = await helpers.by_key(session, key.strip()) if scheme.lower() == "bearer" else None
    if helper is None:
        raise ApiError(401, "bad_key", "This computer's key is unknown. Add it again in Settings.")
    return helper


Helper = Annotated[FinishHelper, Depends(current_helper)]


def _me(helper: FinishHelper, ids: list[str], names: dict[str, dict[str, str]]) -> HelperPoll:
    return HelperPoll(
        helper_id=helper.id,
        name=helper.name,
        ui_url=get_settings().jap_ui_url.rstrip("/"),
        open=[
            HelperJob(
                id=uuid.UUID(i),
                company=names.get(i, {}).get("company", ""),
                title=names.get(i, {}).get("title", ""),
            )
            for i in ids
        ],
    )


@router.get("/me", response_model=HelperPoll)
async def me(
    helper: Helper,
    session: Session,
    platform: Annotated[str | None, Header(alias="X-JAP-Platform")] = None,
) -> HelperPoll:
    """This computer, and it counts as connected; takes no Finish now press."""
    await helpers.seen(session, helper, platform)
    return _me(helper, [], {})


@router.post("/poll", response_model=HelperPoll)
async def poll(
    helper: Helper,
    session: Session,
    platform: Annotated[str | None, Header(alias="X-JAP-Platform")] = None,
) -> HelperPoll:
    """Wait for Finish now presses for this computer; an empty list after POLL_SECONDS."""
    ids: list[str] = []
    for _ in range(max(1, int(POLL_SECONDS / STEP_SECONDS))):
        await helpers.seen(session, helper, platform)
        ids = await flow.claim_finish(session, helper.id)
        if ids:
            break
        await _wait(STEP_SECONDS)
    names = {j["id"]: j for j in await waiting(session)} if ids else {}
    return _me(helper, ids, names)


@router.get("/applications/{app_id}/form")
async def form(app_id: uuid.UUID, helper: Helper, session: Session) -> dict[str, Any]:
    try:
        return await export(session, str(app_id), helper.id)
    except NotWaiting as exc:
        raise ApiError(404, "not_found", str(exc)) from exc


@router.post("/applications/{app_id}/done", status_code=204)
async def done(app_id: uuid.UUID, body: HelperDoneIn, helper: Helper, session: Session) -> None:
    """The helper saw the confirmation: the job is Applied, with its screenshot."""
    app = await session.get(Application, app_id)
    if app is None or app.finish_helper_id != helper.id or not app.finish_opened_at:
        raise ApiError(404, "not_found", "This job was not opened on this computer")
    png = body.screenshot_png_base64
    shot = save_shot(str(app_id), png) if png else None
    try:
        await flow.finished(session, str(app_id), shot)
    except flow.Stop as exc:
        raise ApiError(409, "conflict", str(exc)) from exc
    await send("application/answered", {"application_id": str(app_id)})
    await send("application/submitted", {"application_id": str(app_id)})
