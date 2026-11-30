"""notify-puzzle (PRD 1.42, A8): the email when a job starts waiting at Finish yourself:
puzzle, and one reminder after JAP_PUZZLE_REMIND_HOURS if it is still waiting, so a job held
by a picture puzzle does not go stale (pipeline/alerts.py writes both).

The email goes to the address on My profile through the same mailbox as every JAP email
(E4), so it reaches the phone the way the confirmation does. Like notify-failure, send and
mark-sent are separate steps, so a retry after a sent email never sends it twice. A final
failure is only logged: an alert never changes a status.
"""

import logging
import uuid
from datetime import timedelta

import inngest

from config import get_settings
from database.session import get_sessionmaker
from functions.client import inngest_client
from pipeline import alerts, notify

log = logging.getLogger(__name__)


async def send_step(app_id: str, reminder: bool) -> bool:
    """Send the alert or the reminder; True when one was sent (and needs marking)."""
    async with get_sessionmaker()() as session:
        mail = await alerts.puzzle_alert(session, uuid.UUID(app_id), reminder=reminder)
    if mail is None:
        return False
    await notify.send(mail)
    return True


async def mark_step(app_id: str, reminder: bool) -> None:
    async with get_sessionmaker()() as session:
        await alerts.mark_puzzle_sent(session, uuid.UUID(app_id), reminder=reminder)


async def _failed(ctx: inngest.Context) -> None:
    error = ctx.event.data.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    log.error("Puzzle alert not sent: %s", message)


@inngest_client.create_function(
    fn_id="notify-puzzle",
    trigger=inngest.TriggerEvent(event="application/puzzle"),
    retries=4,
    on_failure=_failed,
    # One alert per job: a second puzzle event for the same job (a retry) is the same alert.
    idempotency="event.data.application_id",
)
async def notify_puzzle(ctx: inngest.Context) -> str:
    app_id = str(ctx.event.data["application_id"])
    if await ctx.step.run("send", send_step, app_id, False):
        await ctx.step.run("mark-sent", mark_step, app_id, False)
    hours = get_settings().jap_puzzle_remind_hours
    if hours <= 0:
        return "alerted"
    await ctx.step.sleep("wait-to-remind", timedelta(hours=hours))
    if await ctx.step.run("remind", send_step, app_id, True):
        await ctx.step.run("mark-reminded", mark_step, app_id, True)
        return "reminded"
    return "alerted"
