"""Finish now inside JAP (PRD 1.44, A7): the job panel's live view of the filled form.

The browser itself is pipeline/apply/live.py. These routes start and stop it, hand the
panel its latest picture (a JPEG, waiting a few seconds for a new one), and pass the
panel's pointer, wheel and key events to it. Like every route here they need my session.
"""

import uuid

from fastapi import APIRouter, Response

from api.errors import ApiError
from database.models import Application
from database.session import Session
from pipeline.apply import flow, live
from schemas.application import LiveInput, LiveOut

router = APIRouter(tags=["applications"])


def _out(x: live.Live | None) -> LiveOut:
    if x is None:
        return LiveOut(state="none", message="", width=live.WIDTH, height=live.HEIGHT, seq=0)
    return LiveOut(
        state=x.state, message=x.message, width=live.WIDTH, height=live.HEIGHT, seq=x.seq
    )


@router.post("/applications/{app_id}/live", response_model=LiveOut)
async def start(app_id: uuid.UUID, session: Session) -> LiveOut:
    """Finish now: open this job's filled form here, to show in its panel."""
    app = await session.get(Application, app_id)
    if app is None:
        raise ApiError(404, "not_found", "No such application")
    if app.status != "needs_input" or not flow.finish_only(app.pending_questions):
        raise ApiError(409, "conflict", "This job is not waiting for you to finish it")
    try:
        return _out(await live.start(str(app_id)))
    except live.Busy as exc:
        raise ApiError(409, "busy", str(exc)) from exc


@router.get("/applications/{app_id}/live", response_model=LiveOut)
async def status(app_id: uuid.UUID) -> LiveOut:
    return _out(live.get(str(app_id)))


@router.get("/applications/{app_id}/live/frame")
async def frame(app_id: uuid.UUID, after: int = 0) -> Response:
    """The newest picture of the form, once there is one newer than `after` (up to 5 s)."""
    x = live.get(str(app_id))
    if x is None:
        return Response(status_code=204, headers={"X-Live-State": "none"})
    await live.next_frame(x, after)
    headers = {"X-Live-State": x.state, "X-Live-Seq": str(x.seq), "Cache-Control": "no-store"}
    if x.frame is None or x.seq <= after:
        return Response(status_code=204, headers=headers)
    return Response(content=x.frame, media_type="image/jpeg", headers=headers)


@router.post("/applications/{app_id}/live/input", status_code=204)
async def press(app_id: uuid.UUID, body: LiveInput) -> None:
    x = live.get(str(app_id))
    if x is None or not x.open:
        raise ApiError(409, "conflict", "The form is not open. Press Finish now.")
    await live.send_input(x, body.model_dump())


@router.delete("/applications/{app_id}/live", response_model=LiveOut)
async def stop(app_id: uuid.UUID) -> LiveOut:
    await live.stop(str(app_id))
    return _out(live.get(str(app_id)))
