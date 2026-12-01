"""Finish now inside JAP (PRD 1.44, A7): the filled form, live in the job panel.

A form with a picture puzzle (CAPTCHA) is never solved or worked around by JAP. Finish now
opens the employer's form here, on JAP's own server, in Chromium, filled in by the same code
JAP submits with (pipeline/apply/form.py). api/live_finish.py shows that browser in the job
panel as a picture that refreshes a few times a second and passes my pointer, wheel and
keys back to it, so I solve the puzzle and press Submit from any computer or the phone,
with nothing installed. When the page confirms the application, JAP keeps a screenshot and
the job is Applied, as with the helper (JAP-11).

A browser runs only while I watch it: it closes when the panel stops asking for pictures
for IDLE_SECONDS, after WAIT_SECONDS in all, or when I press Stop, and the job then stays at
Finish yourself. One browser per job, and at most MAX_LIVE at once, because each one is a
whole Chromium on a small VM. Everything lives in this process and its memory: the form's
files sit in a temporary folder only while the browser is open, and pictures are never kept.
"""

import asyncio
import base64
import contextlib
import logging
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from playwright.async_api import Browser, Error, Page, Playwright, async_playwright

from database.session import get_sessionmaker
from functions.events import send
from observability.logs import event
from pipeline.apply import finish, flow
from pipeline.apply.form import (
    FormError,
    FormField,
    Upload,
    _anchor,
    _fill_all,
    _open_page,
    confirmed_after,
    selector,
)

log = logging.getLogger(__name__)

MAX_LIVE = 2
WAIT_SECONDS = 20 * 60
IDLE_SECONDS = 90  # no picture asked for this long: the panel was closed
KEEP_SECONDS = 120  # how long a finished browser's end state stays readable
FRAME_SECONDS = 0.35  # a new picture this often while someone watches
WATCHED_SECONDS = 5.0  # a picture asked for within this long means someone watches
CHECK_SECONDS = 2.0
WIDTH, HEIGHT = 820, 1000  # narrow enough to read at panel width, tall for the form
LAUNCH: dict[str, Any] = {"channel": "chromium"}  # the full browser, not the headless shell

State = Literal["loading", "ready", "sent", "closed", "failed"]


class Busy(Exception):
    pass


@dataclass
class Live:
    app_id: str
    state: State = "loading"
    message: str = "Opening the form and filling it in…"
    frame: bytes | None = None
    seq: int = 0
    started: float = field(default_factory=time.monotonic)
    watched: float = field(default_factory=time.monotonic)
    ended: float | None = None
    page: Page | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None

    @property
    def open(self) -> bool:
        return self.state in ("loading", "ready")

    def say(self, state: State, message: str) -> None:
        self.state, self.message = state, message
        if state not in ("loading", "ready"):
            self.ended = time.monotonic()
        self.changed.set()


LIVE: dict[str, Live] = {}


def get(app_id: str) -> Live | None:
    live = LIVE.get(app_id)
    if live and live.ended is not None and time.monotonic() - live.ended > KEEP_SECONDS:
        LIVE.pop(app_id, None)
        return None
    return live


async def start(app_id: str) -> Live:
    """Open this job's form, or the browser already open for it."""
    live = get(app_id)
    if live and live.open:
        live.watched = time.monotonic()
        return live
    if sum(1 for x in LIVE.values() if x.open) >= MAX_LIVE:
        raise Busy("Two puzzle forms are open already. Finish or stop one of them first.")
    live = Live(app_id)
    LIVE[app_id] = live
    live.task = asyncio.create_task(_run(live))
    return live


async def stop(app_id: str) -> None:
    live = get(app_id)
    if live and live.open:
        live.say("closed", "Stopped. Nothing was sent; press Finish now to open it again.")
        if live.task:
            live.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await live.task


async def next_frame(live: Live, after: int, wait: float = 5.0) -> None:
    """Wait until there is a picture newer than `after`, or the state changed."""
    live.watched = time.monotonic()
    deadline = time.monotonic() + wait
    while live.seq <= after and live.open and time.monotonic() < deadline:
        live.changed.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(live.changed.wait(), deadline - time.monotonic())


Input = dict[str, Any]
KEYS = {
    "Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft",
    "ArrowRight", "Home", "End", "PageUp", "PageDown", " ",
}  # fmt: skip


async def send_input(live: Live, ev: Input) -> None:
    """One pointer, wheel or key event from the panel, in the page's own pixels."""
    page = live.page
    if page is None or live.state != "ready":
        return
    live.watched = time.monotonic()
    kind = ev.get("kind")
    x = min(max(float(ev.get("x") or 0), 0), WIDTH)
    y = min(max(float(ev.get("y") or 0), 0), HEIGHT)
    async with live.lock:
        try:
            if kind == "down":
                await page.mouse.move(x, y)
                await page.mouse.down()
            elif kind == "move":
                await page.mouse.move(x, y, steps=2)
            elif kind == "up":
                await page.mouse.move(x, y)
                await page.mouse.up()
            elif kind == "wheel":
                await page.mouse.move(x, y)
                await page.mouse.wheel(float(ev.get("dx") or 0), float(ev.get("dy") or 0))
            elif kind == "key" and str(ev.get("key")) in KEYS:
                await page.keyboard.press(str(ev["key"]))
            elif kind == "text":
                await page.keyboard.insert_text(str(ev.get("text") or "")[:500])
        except Error:
            pass  # the page navigated under the pointer; the next event goes to the new one
    await _snap(live)  # show the result at once, not at the next tick


async def _snap(live: Live) -> None:
    if live.page is None:
        return
    try:
        live.frame = await live.page.screenshot(type="jpeg", quality=60)
    except Error:
        return
    live.seq += 1
    live.changed.set()


def _files(data: dict[str, dict[str, str | None]], folder: Path) -> dict[str, Upload]:
    out: dict[str, Upload] = {}
    for key, f in data.items():
        if not f.get("content"):
            continue
        name = str(f.get("name") or "file")
        path = folder / key / Path(name).name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(str(f["content"])))
        out[key] = Upload(path, name, str(f.get("mime") or ""))
    return out


async def _confirmed(page: Page, before: str, anchor: FormField | None) -> bool:
    try:
        body = await page.inner_text("body")
        gone = anchor is not None and await page.locator(selector(anchor.key)).count() == 0
    except Error:
        return False  # navigating after Submit
    return confirmed_after(before, body) or gone


async def _applied(live: Live, png: bytes) -> None:
    shot = finish.save_shot(live.app_id, base64.b64encode(png).decode())
    async with get_sessionmaker()() as session:
        await flow.finished(session, live.app_id, shot)
    live.say("sent", "Sent. JAP saw the confirmation and kept a screenshot.")
    for name in ("application/answered", "application/submitted"):
        try:
            await send(name, {"application_id": live.app_id})
        except Exception:  # noqa: BLE001 - the job is Applied; the email follows on retry
            log.exception("live finish: %s not sent", name)


async def _run(live: Live) -> None:
    pw: Playwright | None = None
    browser: Browser | None = None
    try:
        async with get_sessionmaker()() as session:
            data = await finish.export(session, live.app_id)
        fields = [FormField(**f) for f in data["fields"]]
        with tempfile.TemporaryDirectory(prefix="jap-live-") as tmp:
            files = _files(data["files"], Path(tmp))
            pw = await async_playwright().start()
            browser = await pw.chromium.launch(**LAUNCH)
            context = await browser.new_context(viewport={"width": WIDTH, "height": HEIGHT})
            page = await _open_page(await context.new_page(), data["url"])
            live.page = page
            await _snap(live)
            try:
                await _fill_all(page, fields, data["answers"], files)
                message = "Ready: solve the puzzle and press Submit on the form below."
            except FormError as exc:
                message = f"JAP could not fill everything ({exc}). Fill the rest, then Submit."
            before = await page.inner_text("body")
            anchor = _anchor(fields)
            live.say("ready", message)
            event(log, "apply.live_opened", "Form opened in JAP for the puzzle", keep=True)
            last_check = 0.0
            while live.open:
                now = time.monotonic()
                if now - live.started > WAIT_SECONDS:
                    live.say("closed", "No confirmation in 20 minutes, so the form was closed.")
                    break
                if now - live.watched > IDLE_SECONDS:
                    live.say("closed", "Closed because no one was watching it.")
                    break
                if now - last_check >= CHECK_SECONDS:
                    last_check = now
                    async with live.lock:
                        if await _confirmed(page, before, anchor):
                            await page.wait_for_timeout(1000)
                            png = await page.screenshot(full_page=True)
                            await _applied(live, png)
                            break
                if now - live.watched < WATCHED_SECONDS:
                    async with live.lock:
                        await _snap(live)
                await asyncio.sleep(FRAME_SECONDS)
    except asyncio.CancelledError:
        pass
    except (finish.NotWaiting, flow.Stop) as exc:
        live.say("failed", str(exc))
    except Exception as exc:  # noqa: BLE001 - one form never takes the app down
        log.exception("live finish failed")
        live.say("failed", f"The form could not be opened here ({exc}). Try again.")
    finally:
        live.page = None
        if live.open:
            live.say("closed", "Closed.")
        if browser is not None:
            with contextlib.suppress(Exception):
                await browser.close()
        if pw is not None:
            with contextlib.suppress(Exception):
                await pw.stop()
