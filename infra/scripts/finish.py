"""Finish a job whose form has a picture puzzle, on any of my computers (JAP-11, PRD 1.43 A6-A8).

JAP never solves or works around a CAPTCHA. It fills in everything else and stops before
Submit, and the job shows Finish yourself: puzzle. This opens the same form in a visible
Chromium window, filled in by the same code JAP submits with (backend/pipeline/apply/form.py),
then waits while I solve the puzzle and press Submit. When the page confirms the
application, it sends a screenshot back and the job is Applied (and JAP sends the usual email).

The JAP helper, on macOS, Windows or Linux (A7). Add the computer in Settings, Computers that
finish puzzle jobs; JAP shows its key once, with this command for it:

    uv run --with playwright==1.64.1 --with certifi infra/scripts/finish.py --setup URL KEY

    --setup URL KEY   save the key, get Chromium, start the helper now and at every sign-in,
                      and open JAP once in this computer's browser so Finish now opens here
    --run             the helper itself: waits for Finish now presses over HTTPS
    --status          which computer this is, and whether the helper starts at sign-in
    --remove          stop it, and stop it starting at sign-in

The helper talks to JAP over HTTPS with its own key (backend/api/helper.py), so the computer
needs no ssh, Docker or copy of JAP's data. On the machine that runs the Docker stack, the
older way still works from Terminal, through `docker compose exec`:

    make finish                 the jobs waiting, or the only one
    make finish APP=<id>        that job

The form, answers and files are never printed. The files live in a temporary folder only
while the window is open.
"""

import asyncio
import base64
import json
import os
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).resolve()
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
RECONNECT_SECONDS = (5, 10, 30, 60)  # the helper's waits after JAP stops answering
POLL_TIMEOUT = 60  # the server answers a poll within 25 s
PLAYWRIGHT = "playwright==1.64.1"  # the same as backend/pyproject.toml
LABEL = "com.jap.finish-helper"
OLD_LABELS = ("com.jap.live.finish-helper", "com.jap.dev.finish-helper")  # 1.42, over ssh


def os_name() -> str:
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


# --- Where the key lives -------------------------------------------------------------------


def config_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "JAP"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "JAP"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "jap"


def config_file() -> Path:
    return config_dir() / "finish-helper.json"


def log_file() -> Path:
    return config_dir() / "finish-helper.log"


def load_config() -> dict[str, str]:
    try:
        data = json.loads(config_file().read_text())
    except (OSError, ValueError):
        raise SystemExit(
            "This computer is not set up yet. In JAP, open Settings, Computers that finish "
            "puzzle jobs, add this computer, and run the command it shows."
        ) from None
    return {"url": str(data["url"]).rstrip("/"), "key": str(data["key"])}


def save_config(url: str, key: str) -> None:
    config_dir().mkdir(parents=True, exist_ok=True)
    path = config_file()
    path.write_text(json.dumps({"url": url.rstrip("/"), "key": key}, indent=2))
    if sys.platform != "win32":
        path.chmod(0o600)  # the key is a password for this computer's three helper calls


# --- Talking to JAP over HTTPS --------------------------------------------------------------


class KeyRefused(Exception):
    """JAP does not know this key: the computer was removed in Settings."""


def _tls() -> ssl.SSLContext:
    try:
        import certifi  # a uv Python on macOS may have no CA certificates of its own

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def call(
    cfg: dict[str, str], method: str, path: str, body: dict[str, Any] | None = None,
    timeout: float = 30,
) -> Any:  # fmt: skip
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        cfg["url"] + "/api/helper" + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {cfg['key']}",
            "X-JAP-Platform": os_name(),
            "Content-Type": "application/json",
            "User-Agent": "jap-finish-helper",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_tls()) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise KeyRefused from exc
        try:
            message = json.loads(exc.read())["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = f"HTTP {exc.code}"
        raise RuntimeError(message) from exc
    return json.loads(raw) if raw else None


# --- The Docker way (make finish), on the machine that runs the stack -----------------------


def _compose() -> list[str]:
    return shlex.split(os.environ["JAP_COMPOSE"])


def _cli(*args: str) -> list[str]:
    return [*_compose(), "exec", "-T", "app", "python", "-m", "pipeline.apply.finish", *args]


def app_cli(*args: str, stdin: str | None = None) -> str:
    done = subprocess.run(_cli(*args), capture_output=True, text=True, cwd=ROOT, input=stdin)
    if done.returncode != 0:
        raise SystemExit(done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "failed")
    return done.stdout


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


# --- Opening the form -----------------------------------------------------------------------


def notify(title: str, text: str) -> None:
    """A notification, so a window opened by Finish now is noticed. Best effort: on Windows
    the window itself comes to the front instead."""
    try:
        if sys.platform == "darwin":
            script = f"display notification {json.dumps(text)} with title {json.dumps(title)}"
            subprocess.run(["osascript", "-e", script], capture_output=True, check=False)
        elif sys.platform.startswith("linux") and shutil.which("notify-send"):
            subprocess.run(["notify-send", title, text], capture_output=True, check=False)
    except OSError:
        pass


def _files(data: dict[str, dict[str, str | None]], folder: Path) -> dict[str, Upload]:
    """The resume and cover letter, written into `folder` under the names the employer will
    see; an older stack that sends paths only is read from DATA as before."""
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


async def finish(data: dict[str, Any], report: Callable[[bytes], Awaitable[None]]) -> bool:
    """Open one job's form filled in and wait for the confirmation; True when Applied."""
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
    await report(png)
    print("Confirmed. The job is Applied, with a screenshot of the confirmation.")
    return True


async def finish_here(app_id: str) -> bool:
    """make finish: the form through `docker compose exec`."""
    data = json.loads(app_cli("export", app_id))

    async def report(png: bytes) -> None:
        app_cli("done", app_id, "-", stdin=base64.b64encode(png).decode())

    return await finish(data, report)


# --- The helper (A7) ------------------------------------------------------------------------


async def _open(cfg: dict[str, str], job: dict[str, str], busy: set[str]) -> None:
    """One Finish now press: notify, open the form, and tell how it ended."""
    app_id = str(job["id"])
    if app_id in busy:
        return  # its window is open already
    busy.add(app_id)
    where = f"{job.get('title') or 'The job'} at {job.get('company') or 'the company'}"
    notify("JAP: solve the puzzle", f"{where}: the form is opening, filled in.")

    async def report(png: bytes) -> None:
        shot = {"screenshot_png_base64": base64.b64encode(png).decode()}
        await asyncio.to_thread(call, cfg, "POST", f"/applications/{app_id}/done", shot, 120)

    try:
        data = await asyncio.to_thread(call, cfg, "GET", f"/applications/{app_id}/form")
        if await finish(data, report):
            notify("JAP: sent", f"{where} is Applied.")
    except (SystemExit, Exception) as exc:  # noqa: BLE001 - one job never stops the helper
        print(f"Could not finish {app_id}: {exc}", flush=True)
        notify("JAP: could not open the form", f"{where}: {exc}")
    finally:
        busy.discard(app_id)


def _single() -> Any:
    """Hold a lock for as long as the helper runs, so a second one (started at sign-in and
    from Terminal) exits instead of opening every form twice."""
    config_dir().mkdir(parents=True, exist_ok=True)
    handle = open(config_dir() / "finish-helper.lock", "a+")  # noqa: SIM115 - held until exit
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("The JAP helper is already running on this computer.") from None
    return handle


async def run() -> None:
    """Wait for Finish now presses meant for this computer and open each one's form. When JAP
    stops answering (asleep, offline, a restart) it tries again, waiting longer each time."""
    cfg = load_config()
    _lock = _single()  # held until the helper exits
    busy: set[str] = set()
    tasks: set[asyncio.Task[None]] = set()
    failures = 0
    name = ""
    print(f"JAP helper for {cfg['url']}: waiting for Finish now. Ctrl-C stops it.", flush=True)
    while True:
        try:
            got = await asyncio.to_thread(call, cfg, "POST", "/poll", {}, POLL_TIMEOUT)
        except KeyRefused:
            print(
                "JAP no longer knows this computer's key: it was removed in Settings. Add it "
                "again there and run the setup command it shows.",
                flush=True,
            )
            await asyncio.sleep(300)
            cfg = load_config()  # a new setup replaces the key while this runs
            continue
        except Exception as exc:  # noqa: BLE001 - offline, asleep, JAP restarting
            wait = RECONNECT_SECONDS[min(failures, len(RECONNECT_SECONDS) - 1)]
            failures += 1
            print(f"JAP helper: no answer from JAP ({exc}); again in {wait}s.", flush=True)
            await asyncio.sleep(wait)
            continue
        if got["name"] != name:
            name = got["name"]
            print(f"JAP helper: connected as {name}.", flush=True)
        failures = 0
        for job in got["open"]:
            task = asyncio.create_task(_open(cfg, job, busy))
            tasks.add(task)
            task.add_done_callback(tasks.discard)


# --- Starting at sign-in, per system --------------------------------------------------------


def _command() -> list[str]:
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("The helper needs uv: https://docs.astral.sh/uv/getting-started/")
    return [uv, "run", "--quiet", "--with", PLAYWRIGHT, "--with", "certifi", "python", str(SCRIPT),
            "--run"]  # fmt: skip


def _launch_agent(label: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _windows_startup() -> Path:
    appdata = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    startup = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return startup / "JAP helper.vbs"


def _linux_autostart() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "autostart" / "jap-finish-helper.desktop"


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _launchctl(*args: str) -> None:
    subprocess.run(["launchctl", *args], capture_output=True, check=False)


def install_autostart() -> str:
    cmd = _command()
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        for old in OLD_LABELS:  # the 1.42 helper, which reached live over ssh
            if _launch_agent(old).exists():
                _launchctl("bootout", f"{domain}/{old}")
                _launch_agent(old).unlink()
        plist = _launch_agent(LABEL)
        plist.parent.mkdir(parents=True, exist_ok=True)
        args = "".join(f"<string>{_xml(a)}</string>" for a in cmd)
        log = _xml(str(log_file()))
        plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f"<key>Label</key><string>{LABEL}</string>\n"
            f"<key>ProgramArguments</key><array>{args}</array>\n"
            f"<key>WorkingDirectory</key><string>{_xml(str(ROOT))}</string>\n"
            "<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>\n"
            "<key>ProcessType</key><string>Interactive</string>\n"
            "<key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key>"
            "<string>1</string></dict>\n"
            f"<key>StandardOutPath</key><string>{log}</string>\n"
            f"<key>StandardErrorPath</key><string>{log}</string>\n"
            "</dict></plist>\n"
        )
        _launchctl("bootout", f"{domain}/{LABEL}")
        _launchctl("bootstrap", domain, str(plist))
        return "It starts at every sign-in (a login item), and again if it ever stops."
    if sys.platform == "win32":
        start = _windows_startup()
        start.parent.mkdir(parents=True, exist_ok=True)
        # cmd /c "<command> >> "<log>" 2>&1": the outer quotes keep cmd from eating the
        # inner ones; a VBScript string doubles every quote. 0 runs it with no window.
        inner = " ".join(f'"{a}"' for a in cmd) + f' >> "{log_file()}" 2>&1'
        line = f'cmd /c "{inner}"'.replace('"', '""')
        start.write_text(
            'Set shell = CreateObject("WScript.Shell")\n'
            f'shell.CurrentDirectory = "{ROOT}"\n'
            f'shell.Run "{line}", 0, False\n'
        )
        subprocess.Popen(["wscript", str(start)], cwd=ROOT)
        return "It starts at every sign-in (the Startup folder), with no window of its own."
    desktop = _linux_autostart()
    desktop.parent.mkdir(parents=True, exist_ok=True)
    exec_line = " ".join(shlex.quote(a) for a in cmd)
    log = shlex.quote(str(log_file()))
    shell = f"cd {shlex.quote(str(ROOT))} && exec {exec_line} >> {log} 2>&1"
    desktop.write_text(
        "[Desktop Entry]\nType=Application\nName=JAP helper\n"
        f"Exec=sh -c {shlex.quote(shell)}\n"
        "X-GNOME-Autostart-enabled=true\nNoDisplay=true\n"
    )
    with open(log_file(), "a") as out:
        subprocess.Popen(cmd, cwd=ROOT, stdout=out, stderr=out, start_new_session=True)
    return "It starts at every sign-in (~/.config/autostart)."


def remove_autostart() -> None:
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        for label in (LABEL, *OLD_LABELS):
            _launchctl("bootout", f"{domain}/{label}")
            _launch_agent(label).unlink(missing_ok=True)
    elif sys.platform == "win32":
        _windows_startup().unlink(missing_ok=True)
        print("If it is running now, end it in Task Manager (python, JAP helper) or sign out.")
    else:
        _linux_autostart().unlink(missing_ok=True)
        subprocess.run(["pkill", "-f", f"{SCRIPT} --run"], capture_output=True, check=False)


def autostart_installed() -> bool:
    if sys.platform == "darwin":
        return _launch_agent(LABEL).exists()
    if sys.platform == "win32":
        return _windows_startup().exists()
    return _linux_autostart().exists()


def setup(url: str, key: str) -> None:
    if not url.startswith(("https://", "http://")) or not key.startswith("jap_fh_"):
        raise SystemExit("usage: finish.py --setup https://<your JAP> jap_fh_<key from Settings>")
    cfg = {"url": url.rstrip("/"), "key": key}
    try:
        me = call(cfg, "GET", "/me")
    except KeyRefused:
        raise SystemExit("JAP does not know that key. Add the computer again in Settings.") from (
            None
        )
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"Could not reach JAP at {url} ({exc}).") from None
    save_config(url, key)
    print(f"This computer is {me['name']} in JAP.")
    print("Getting the Chromium that opens the forms (once; it can take a minute)...")
    got = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False)
    if got.returncode != 0:
        raise SystemExit("Could not get Chromium (see above). Check the internet, then retry.")
    print("The JAP helper is running. " + install_autostart())
    pair = f"{me['ui_url']}/?finish-helper={me['helper_id']}"
    print("Opening JAP in this computer's browser, so Finish now pressed here opens here:")
    print(f"  {pair}")
    webbrowser.open(pair)


def status() -> None:
    cfg = load_config()
    print(f"JAP: {cfg['url']}  (key saved in {config_file()})")
    try:
        me = call(cfg, "GET", "/me")
        print(f"This computer is {me['name']} in JAP, and the key works.")
    except KeyRefused:
        print("JAP no longer knows this key: the computer was removed in Settings.")
    except Exception as exc:  # noqa: BLE001
        print(f"Could not reach JAP ({exc}).")
    print("Starts at sign-in: " + ("yes" if autostart_installed() else "no"))
    if log_file().exists():
        print(f"Last lines of {log_file()}:")
        lines = log_file().read_text(errors="replace").splitlines()[-5:]
        print("\n".join(f"  {line}" for line in lines))


def remove() -> None:
    remove_autostart()
    config_file().unlink(missing_ok=True)
    print("The JAP helper is off on this computer. Remove it in JAP Settings too, to end its key.")


def main(argv: list[str]) -> None:
    if argv[:1] == ["--setup"] and len(argv) == 3:
        setup(argv[1], argv[2])
    elif argv == ["--run"]:
        try:
            asyncio.run(run())
        except KeyboardInterrupt:
            pass
    elif argv == ["--status"]:
        status()
    elif argv == ["--remove"]:
        remove()
    elif argv and argv[0].startswith("--"):
        raise SystemExit(__doc__)
    else:
        asyncio.run(finish_here(pick(argv[0] if argv else None)))


if __name__ == "__main__":
    main(sys.argv[1:])
