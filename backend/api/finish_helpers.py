"""Settings, Computers that finish puzzle jobs (A7, PRD 1.43): add, list and remove the
computers whose JAP helper opens Finish now forms. Needs a signed-in session, like every
other settings route; the helpers themselves call api/helper.py with their own key."""

import uuid

from fastapi import APIRouter

from api.errors import ApiError
from config import get_settings
from database.models import FinishHelper
from database.session import Session
from pipeline.apply import helpers
from schemas.application import FinishHelperAdded, FinishHelperIn, FinishHelperOut

router = APIRouter(tags=["finish-helpers"])


def to_out(helper: FinishHelper) -> FinishHelperOut:
    return FinishHelperOut(
        id=helper.id,
        name=helper.name,
        platform=helper.platform,
        connected=helpers.connected(helper),
        last_seen_at=helper.last_seen_at,
        created_at=helper.created_at,
    )


@router.get("/finish-helpers", response_model=list[FinishHelperOut])
async def list_helpers(session: Session) -> list[FinishHelperOut]:
    return [to_out(h) for h in await helpers.all_helpers(session)]


@router.post("/finish-helpers", response_model=FinishHelperAdded, status_code=201)
async def add_helper(body: FinishHelperIn, session: Session) -> FinishHelperAdded:
    """A new computer. Its key is in this answer only: JAP keeps just its SHA-256."""
    name = body.name.strip()
    if not name:
        raise ApiError(422, "invalid", "Give the computer a name")
    helper, key = await helpers.add(session, name)
    return FinishHelperAdded(
        **to_out(helper).model_dump(), key=key, api_url=get_settings().jap_ui_url.rstrip("/")
    )


@router.delete("/finish-helpers/{helper_id}", status_code=204)
async def remove_helper(helper_id: uuid.UUID, session: Session) -> None:
    """The computer's key stops working at once; a press meant for it goes to any computer."""
    if not await helpers.remove(session, helper_id):
        raise ApiError(404, "not_found", "That computer was already removed")
