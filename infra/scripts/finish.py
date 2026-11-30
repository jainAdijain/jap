"""Finish a job whose form has a picture puzzle, on this Mac (JAP-11, PRD 1.42 A6 to A8).

JAP never solves or works around a CAPTCHA. It fills in everything else and stops before
Submit, and the job shows Finish yourself: puzzle. This opens the same form in a visible
Chromium window, filled in by the same code JAP submits with (backend/pipeline/apply/form.py),
then waits while you solve the puzzle and press Submit. When the page confirms the
application, it sends a screenshot back and the job is Applied (and JAP sends the usual email).

    make finish                 the jobs waiting, or the only one
    make finish APP=<id>        that job
    make finish-watch           the JAP helper: opens each job as you press Finish now in
                                the job panel (A7); make finish-helper keeps it running

The form, answers and files come from the app container through a pipe and are never
printed. The files travel in that pipe and live in a temporary folder only while the window
is open, because live runs on the VM and this Mac has no copy of its data folder.
Runs on the Mac with `uv run --with playwright`, not in Docker: a container has no screen.
"""

import asyncio
import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from playwright.async_api import Error, async_playwright  # noqa: E402

from pipeline.apply.form import (  # noqa: E402
    FormError,
    FormField,
    Upload,
    _anchor,
    _fill_all,
    _open_page,
    confirmed_after,
    selector,
)

WAIT_SECONDS = 20 * 60
DATA = ROOT / os.environ.get("JAP_DATA_HOST_DIR", "data")
RECONNECT_SECONDS = (5, 10, 30, 60)  # the helper's waits after the stack stops answering


def _compose() -> list[str]:
    return shlex.split(os.environ["JAP_COMPOSE"])


def _cli(*args: str) -> list[str]:
    return [*_compose(), "exec", "-T", "app", "python", "-m", "pipeline.apply.finish", *args]


def app_cli(*args: str, stdin: str | None = None) -> str:
    done = subprocess.run(_cli(*args), capture_output=True, text=True, cwd=ROOT, input=stdin)
    if done.returncode != 0:
        raise SystemExit(done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "failed")
    return done.stdout


def notify(title: str, text: str) -> None:
    """A macOS notification, so a window opened by Finish now is noticed. Best effort."""
    if sys.platform != "darwin":
        return
    script = f"display notification {json.dumps(text)} with title {json.dumps(title)}"
    subprocess.run(["osascript", "-e", script], capture_output=True, check=False)


def pick(arg: str | None) -> str:
    if arg:
        return arg
    jobs = json.loads(app_cli("list"))
    if not jobs:
        raise SystemExit("No job is waiting for you to finish it.")
    if len(jobs) == 1:
        return str(jobs[0]["id"])
    print("Jobs waiting for you to finish them (make finish APP=<id>):")
    for j in jobs:
        print(f"  {j['id']}  {j['company']}: {j['title']}")
    raise SystemExit(0)


def _files(data: dict[str, dict[str, str | None]], folder: Path) -> dict[str, Upload]:
    """The resume and cover letter, written from the pipe into `folder` under the names the
    employer will see; an older stack that sends paths only is read from DATA as before."""
    out: dict[str, Upload] = {}
    for key, f in data.items():
        name, mime = str(f.get("name") or "file"), str(f.get("mime") or "")
        if f.get("content"):
            path = folder / key / Path(name).name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(str(f["content"])))
            out[key] = Upload(path, name, mime)
        elif f.get("path"):
            out[key] = Upload(DATA / str(f["path"]), name, mime)
    return out


async def finish(app_id: str) -> bool:
    """Open one job's form filled in and wait for the confirmation; True when Applied."""
    data = json.loads(app_cli("export", app_id))
    fields = [FormField(**f) for f in data["fields"]]
    answers: dict[str, str] = data["answers"]
    with tempfile.TemporaryDirectory(prefix="jap-finish-") as tmp:
        files = _files(data["files"], Path(tmp))
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=False)
            page = await browser.new_page()
            page = await _open_page(page, data["url"])
            try:
                await _fill_all(page, fields, answers, files)
            except FormError as exc:
                print(f"JAP could not fill everything ({exc}). Fill the rest in the window.")
            await page.bring_to_front()
            before = await page.inner_text("body")
            print("The form is filled in. Solve the puzzle and press Submit in the browser window.")
            print("Waiting up to 20 minutes for the page to confirm the application...")
            anchor = _anchor(fields)
            confirmed = False
            for _ in range(WAIT_SECONDS // 2):
                if page.is_closed():
                    break
                try:
                    body = await page.inner_text("body")
                    gone = (
                        anchor is not None and await page.locator(selector(anchor.key)).count() == 0
                    )
                except Error:
                    await asyncio.sleep(2)  # the page is navigating after Submit
                    continue
                if confirmed_after(before, body) or gone:
                    confirmed = True
                    break
                await asyncio.sleep(2)
            if not confirmed:
                print("No confirmation seen. If you sent it, press I sent it in the job's panel.")
                await browser.close()
                return False
            png = await page.screenshot(full_page=True)
            await browser.close()
    app_cli("done", app_id, "-", stdin=base64.b64encode(png).decode())
    print("Confirmed. The job is Applied, with a screenshot of the confirmation.")
    return True


async def _open(job: dict[str, str], busy: set[str]) -> None:
    """One Finish now press: notify, open the form, and tell how it ended."""
    app_id = job["open"]
    if app_id in busy:
        return  # its window is open already
    busy.add(app_id)
    where = f"{job.get('title') or 'The job'} at {job.get('company') or 'the company'}"
    notify("JAP: solve the puzzle", f"{where}: the form is opening, filled in.")
    try:
        if await finish(app_id):
            notify("JAP: sent", f"{where} is Applied.")
    except (SystemExit, Exception) as exc:  # noqa: BLE001 - one job never stops the helper
        print(f"Could not finish {app_id}: {exc}", flush=True)
        notify("JAP: could not open the form", f"{where}: {exc}")
    finally:
        busy.discard(app_id)


async def watch() -> None:
    """The JAP helper (A7): keep one `watch` open in the app container and open each job's
    form as I press Finish now. When the stack stops answering (the Mac slept, the VM
    restarted) it connects again, waiting a little longer each time."""
    busy: set[str] = set()
    tasks: set[asyncio.Task[None]] = set()
    failures = 0
    print("JAP helper: waiting for Finish now presses. Ctrl-C stops it.", flush=True)
    while True:
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *_cli("watch"), cwd=ROOT, stdout=asyncio.subprocess.PIPE
        )
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode().strip()
            if not line:
                continue  # the container's keep-alive
            job = json.loads(line)
            task = asyncio.create_task(_open(job, busy))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        await proc.wait()
        failures = 0 if time.monotonic() - started > 60 else failures + 1
        wait = RECONNECT_SECONDS[min(failures, len(RECONNECT_SECONDS) - 1)]
        print(f"JAP helper: lost the stack (exit {proc.returncode}); again in {wait}s.", flush=True)
        await asyncio.sleep(wait)


if __name__ == "__main__":
    if sys.argv[1:] == ["--watch"]:
        try:
            asyncio.run(watch())
        except KeyboardInterrupt:
            pass
    else:
        asyncio.run(finish(pick(sys.argv[1] if len(sys.argv) > 1 else None)))
