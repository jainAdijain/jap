"""Apply in Review mode: the database steps of apply-listing and the API around them.

The browser is replaced by stubs here (tests/test_apply_form.py drives a real one), and the
model by the OpenRouter stub from test_llm_call, which fails if it sees a personal value.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

import llm.client as client
from config import get_settings
from database.session import get_sessionmaker
from pipeline import notify
from pipeline.apply import finish, flow
from pipeline.apply.form import FormField, FormRead, SubmitResult
from pipeline.matching import Criteria, refilter
from tests.test_llm_call import Stub

FORM = [
    FormField("first", "First Name", "text", True),
    FormField("last", "Last Name", "text", True),
    FormField("email", "Email", "email", True),
    FormField("resume", "Resume/CV", "file", True),
    FormField("linkedin", "LinkedIn Profile", "text", False),
    FormField("hear", "How did you hear about us?", "select", False, ["LinkedIn", "Friend"]),
]
WHY = FormField("why", "Why do you want to work at Acme?", "textarea", True, max_chars=600)
NOTICE = FormField("notice", "What is your notice period?", "text", True)
AUTH = FormField("auth", "Are you legally authorized to work in India?", "radio", True,
                 ["Yes", "No"])  # fmt: skip
RESUME_TEXT = "Asha Rao\nBackend engineer. Python, FastAPI, Postgres. Built a payments API."


def _profile(sql: psycopg.Connection[Any], cap: int = 20) -> None:
    sql.execute(
        "INSERT INTO profile (full_name, email, phone, links, target_roles, locations, daily_cap)"
        " VALUES ('Asha Rao', 'asha.rao@example.com', '+91 98765 43210', %s,"
        " '{Backend Engineer}', '{Bangalore}', %s)",
        (json.dumps([{"label": "LinkedIn", "url": "https://linkedin.com/in/asharao"}]), cap),
    )


def _resume(sql: psycopg.Connection[Any], data_dir: Path) -> str:
    path = data_dir / "resume.pdf"
    path.write_bytes(b"%PDF-1.4 resume")
    row = sql.execute(
        "INSERT INTO resume_version (file_path, file_sha256, original_name, mime, text, is_active)"
        " VALUES (%s, %s, 'Asha-Rao.pdf', 'application/pdf', %s, true) RETURNING id",
        (str(path), "0" * 64, RESUME_TEXT),
    ).fetchone()
    assert row is not None
    return str(row[0])


def _listing(
    sql: psycopg.Connection[Any], title: str = "Backend Engineer", ext: str = "1",
    company: str = "Acme",
) -> str:  # fmt: skip
    """A listed, Not applied listing with one open Greenhouse posting."""
    row = sql.execute(
        "INSERT INTO company (name, canonical_name) VALUES (%s, lower(%s))"
        " ON CONFLICT (canonical_name) DO UPDATE SET name = EXCLUDED.name RETURNING id",
        (company, company),
    ).fetchone()
    assert row is not None
    company_id = row[0]
    board = sql.execute(
        "INSERT INTO watched_board (ats, board_token, display_name, origin, company_id)"
        " VALUES ('greenhouse', lower(%s), %s, 'user', %s)"
        " ON CONFLICT (ats, board_token) DO UPDATE SET active = true RETURNING id",
        (company, company, company_id),
    ).fetchone()
    assert board is not None
    role = title.lower()
    listing = sql.execute(
        "INSERT INTO listing (company_id, canonical_role, title_display, matched, last_posted_at)"
        " VALUES (%s, %s, %s, '{role}', now()) RETURNING id",
        (company_id, role, title),
    ).fetchone()
    assert listing is not None
    posting = sql.execute(
        "INSERT INTO posting (source, external_id, watched_board_id, listing_id, company_name_raw,"
        " title_raw, canonical_role, posting_url, apply_url, description_html, description_text,"
        " description_hash, raw_payload, locations) VALUES ('greenhouse', %s, %s, %s, %s, %s, %s,"
        " %s, %s, '<p>Build payment APIs.</p>', 'Build payment APIs in Python.', 'h', '{}',"
        " '{Bangalore}') RETURNING id",
        (
            ext,
            board[0],
            listing[0],
            company,
            title,
            role,
            f"https://example.com/jobs/{ext}",
            f"https://example.com/jobs/{ext}/apply",
        ),  # fmt: skip
    ).fetchone()
    assert posting is not None
    sql.execute(
        "UPDATE listing SET primary_posting_id = %s WHERE id = %s", (posting[0], listing[0])
    )
    return str(listing[0])


@pytest.fixture
def setup(db: str, sql: psycopg.Connection[Any], tmp_path: Path) -> dict[str, Any]:
    _profile(sql)
    return {"resume": _resume(sql, tmp_path), "listing": _listing(sql), "data": tmp_path}


def _fake_form(
    monkeypatch: pytest.MonkeyPatch, fields: list[FormField], captcha: bool = False
) -> None:
    async def read(url: str, screenshot: Path | None = None) -> FormRead:
        return FormRead(fields=list(fields), captcha=captcha)

    monkeypatch.setattr(flow, "read_form", read)


async def _prepare(listing_id: str) -> str:
    """create-attempt, snapshot, read-form, map-fields, as apply-listing runs them."""
    async with get_sessionmaker()() as session:
        app_id = await flow.create_attempt(session, listing_id, None)
        url = await flow.snapshot(session, app_id)
        await flow.read_and_save(session, app_id, url)
        await flow.map_fields(session, app_id)
    return app_id


def _status(sql: psycopg.Connection[Any], app_id: str) -> tuple[str, str]:
    row = sql.execute(
        "SELECT a.status, l.status FROM application a JOIN listing l ON l.id = a.listing_id"
        " WHERE a.id = %s",
        (app_id,),
    ).fetchone()
    assert row is not None
    return str(row[0]), str(row[1])


async def test_apply_now_stops_at_ready_for_review(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient, events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    resp = await api.post(f"/api/listings/{setup['listing']}/apply")
    assert resp.status_code == 202
    assert events == [("listing/apply.requested", {"listing_id": setup["listing"], "run_id": None})]

    _fake_form(monkeypatch, FORM)
    submitted: list[str] = []

    async def no_submit(*args: Any) -> SubmitResult:
        submitted.append("yes")
        return SubmitResult(confirmed=True, screenshot=False, clicked=True)

    monkeypatch.setattr(flow, "submit_form", no_submit)
    app_id = await _prepare(setup["listing"])
    assert _status(sql, app_id) == ("ready_for_review", "ready_for_review")
    assert submitted == []  # Review mode: nothing is submitted before Approve

    detail = (await api.get(f"/api/listings/{setup['listing']}")).json()
    app = detail["application"]
    got = {f["label"]: (f["value"], f["filled_from"]) for f in app["fields"]}
    assert got == {
        "First Name": ("Asha", "profile:first_name"),
        "Last Name": ("Rao", "profile:last_name"),
        "Email": ("asha.rao@example.com", "profile:email"),
        "Resume/CV": ("Asha-Rao.pdf", "resume"),
        "LinkedIn Profile": ("https://linkedin.com/in/asharao", "profile:linkedin"),
        "How did you hear about us?": ("", ""),  # optional and not in the bank: left empty
    }
    assert app["jd"]["text"] == "Build payment APIs in Python." and app["jd"]["captured_at"]
    assert detail["status"] == "ready_for_review"
    assert detail["apply_blocked"] == "This job is already being prepared"
    again = await api.post(f"/api/listings/{setup['listing']}/apply")
    assert again.status_code == 409


async def test_edit_skip_and_undo(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient, events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    _fake_form(monkeypatch, FORM)
    app_id = await _prepare(setup["listing"])
    edited = await api.put(f"/api/applications/{app_id}", json={"answers": {"hear": "Friend"}})
    assert edited.status_code == 200
    hear = next(f for f in edited.json()["fields"] if f["key"] == "hear")
    assert (hear["value"], hear["filled_from"]) == ("Friend", "you")
    bad = await api.put(f"/api/applications/{app_id}", json={"answers": {"nope": "x"}})
    assert bad.status_code == 422

    skipped = await api.post(f"/api/listings/{setup['listing']}/skip")
    assert skipped.json()["status"] == "skipped"
    assert _status(sql, app_id) == ("cancelled", "skipped")
    assert events[-1] == ("application/cancelled", {"listing_id": setup["listing"]})
    assert (await api.post(f"/api/applications/{app_id}/approve")).status_code == 409
    assert (await api.post(f"/api/listings/{setup['listing']}/apply")).status_code == 409
    undone = await api.post(f"/api/listings/{setup['listing']}/unskip")
    assert undone.json()["status"] == "not_applied" and undone.json()["apply_blocked"] is None


@pytest.mark.usefixtures("openrouter_writer")
async def test_required_free_text_is_drafted_from_the_jd(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient,
) -> None:  # fmt: skip
    _fake_form(monkeypatch, [*FORM, WHY])
    draft = "I want to build Acme's payment APIs in Python, as I did for [NAME]'s last team."
    stub = Stub([json.dumps({"answer": draft, "needs_my_fact": False, "missing_fact": ""})])
    monkeypatch.setattr(client, "chat", stub)
    app_id = await _prepare(setup["listing"])
    assert _status(sql, app_id)[0] == "ready_for_review"
    body = stub.bodies[0]["messages"][1]["content"]
    assert "Why do you want to work at Acme?" in body and "Build payment APIs" in body
    assert "Company: Acme" in body and "Role: Backend Engineer" in body
    app = (await api.get(f"/api/applications/{app_id}")).json()
    why = next(f for f in app["fields"] if f["key"] == "why")
    assert why["filled_from"] == "drafted"
    assert why["value"] == draft.replace("[NAME]", "Asha Rao")  # restored locally
    bank = sql.execute("SELECT count(*) FROM answer_bank").fetchone()
    assert bank == (0,)  # a draft is not saved unless I save it


def test_answer_prompt_asks_for_json() -> None:
    """Every prompt names its JSON: a provider that ignores response_format otherwise
    replies in prose, and the draft fails (the Apply now bug of 30 Oct 2026)."""
    from llm.call import PROMPTS

    for path in PROMPTS.glob("*.md"):
        assert "JSON" in path.read_text(), f"{path.name} doesn't ask for JSON"


@pytest.mark.usefixtures("openrouter_writer")
async def test_drafted_answer_in_a_code_fence_still_reaches_review(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    _fake_form(monkeypatch, [*FORM, WHY])
    reply = json.dumps(
        {"answer": "Acme's payment APIs.", "needs_my_fact": False, "missing_fact": ""}
    )
    stub = Stub([f"```json\n{reply}\n```"])
    monkeypatch.setattr(client, "chat", stub)
    app_id = await _prepare(setup["listing"])
    assert _status(sql, app_id)[0] == "ready_for_review"
    assert stub.bodies[0]["model"] == "anthropic/claude-sonnet-4.5"  # the writer slot


async def test_claude_writer_answers_free_text_so_no_model_is_asked(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient,
) -> None:  # fmt: skip
    """JAP_WRITER=claude (the default, PRD 1.27 W10): a free-text question never goes to
    OpenRouter; it waits at Needs input for the Claude writer and is not a failed draft."""
    _fake_form(monkeypatch, [*FORM, WHY])
    stub = Stub([])  # any model call would fail the test
    monkeypatch.setattr(client, "chat", stub)
    run = sql.execute(
        "INSERT INTO run (trigger, mode, status, counts) VALUES ('manual', 'find_and_apply',"
        " 'running', '{}') RETURNING id"
    ).fetchone()
    assert run is not None
    async with get_sessionmaker()() as session:
        app_id = await flow.create_attempt(session, setup["listing"], str(run[0]))
        url = await flow.snapshot(session, app_id)
        await flow.read_and_save(session, app_id, url)
        await flow.map_fields(session, app_id)
    assert stub.bodies == []
    assert _status(sql, app_id)[0] == "needs_input"
    app = (await api.get(f"/api/applications/{app_id}")).json()
    (q,) = app["pending"]
    assert q["key"] == "why" and q["reason"] == "Waiting for the AI writer"
    assert not q.get("draft_failed")
    counts = sql.execute("SELECT counts FROM run WHERE id = %s", (run[0],)).fetchone()
    assert counts is not None and "draft_failed" not in counts[0]


@pytest.mark.usefixtures("openrouter_writer")
async def test_writer_failure_shows_on_the_question_and_the_run(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient,
) -> None:  # fmt: skip
    _fake_form(monkeypatch, [*FORM, WHY])
    monkeypatch.setattr(client, "chat", Stub(["Prose, not JSON.", "Prose again."]))
    run = sql.execute(
        "INSERT INTO run (trigger, mode, status, counts) VALUES ('manual', 'find_and_apply',"
        " 'running', '{}') RETURNING id"
    ).fetchone()
    assert run is not None
    async with get_sessionmaker()() as session:
        app_id = await flow.create_attempt(session, setup["listing"], str(run[0]))
        url = await flow.snapshot(session, app_id)
        await flow.read_and_save(session, app_id, url)
        await flow.map_fields(session, app_id)
    assert _status(sql, app_id)[0] == "needs_input"
    app = (await api.get(f"/api/applications/{app_id}")).json()
    (q,) = app["pending"]
    assert q["key"] == "why" and q["draft_failed"] is True
    assert q["reason"].startswith("JAP couldn't draft an answer: anthropic/claude-sonnet-4.5")
    counts = sql.execute("SELECT counts FROM run WHERE id = %s", (run[0],)).fetchone()
    assert counts is not None
    assert counts[0]["draft_failed"] == 1 and counts[0]["needs_input"] == 1


async def test_facts_only_i_know_go_to_needs_input_and_the_answer_bank(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient, events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    _fake_form(monkeypatch, [*FORM, NOTICE, AUTH])
    monkeypatch.setattr(client, "chat", Stub([]))  # no model call for these
    app_id = await _prepare(setup["listing"])
    assert _status(sql, app_id) == ("needs_input", "needs_input")
    app = (await api.get(f"/api/applications/{app_id}")).json()
    assert [q["key"] for q in app["pending"]] == ["notice", "auth"]
    assert app["pending"][1]["options"] == ["Yes", "No"]

    partial = await api.post(
        f"/api/applications/{app_id}/answer", json={"answers": {"notice": "30 days"}}
    )
    assert partial.status_code == 422
    resp = await api.post(
        f"/api/applications/{app_id}/answer",
        json={"answers": {"notice": "30 days", "auth": "Yes"}, "save_to_bank": True},
    )
    assert resp.status_code == 200 and resp.json()["status"] == "preparing"
    assert events[-1] == ("application/answered", {"application_id": app_id})
    bank = (await api.get("/api/answers")).json()
    assert {(a["question"], a["answer"]) for a in bank} == {
        ("What is your notice period?", "30 days"),
        ("Are you legally authorized to work in India?", "Yes"),
    }
    async with get_sessionmaker()() as session:
        mapped = await flow.map_fields(session, app_id)  # back to step 5 with my answers
    assert mapped.status == "ready_for_review"

    # The next job asking the same questions is filled from the answer bank.
    other = _listing(sql, "Platform Engineer", ext="2")
    app2 = await _prepare(other)
    assert _status(sql, app2)[0] == "ready_for_review"
    fields = {f["key"]: f for f in (await api.get(f"/api/applications/{app2}")).json()["fields"]}
    assert (fields["notice"]["value"], fields["notice"]["filled_from"]) == (
        "30 days",
        "answer_bank",
    )
    assert fields["auth"]["value"] == "Yes"


async def test_captcha_and_missing_files_block(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient,
) -> None:  # fmt: skip
    """A file JAP doesn't have is asked for first; the puzzle stays for me to finish."""
    _fake_form(monkeypatch, [*FORM, FormField("t", "Transcript", "file", True)], captcha=True)
    app_id = await _prepare(setup["listing"])
    app = (await api.get(f"/api/applications/{app_id}")).json()
    assert app["status"] == "needs_input"
    assert [(q["key"], q["blocked"]) for q in app["pending"]] == [("captcha", True), ("t", True)]
    resp = await api.post(f"/api/applications/{app_id}/answer", json={"answers": {}})
    assert resp.status_code == 409


async def test_a_puzzle_is_finish_yourself(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient, events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    """JAP-11: a form with a picture puzzle is filled in and waits at Finish yourself:
    puzzle, in Automatic mode too; never skipped and never submitted by JAP. I finish it on
    my computer (make finish) or press I sent it, and the job is Applied."""
    sql.execute("UPDATE profile SET apply_mode = 'automatic'")
    _fake_form(monkeypatch, FORM, captcha=True)
    app_id = await _prepare(setup["listing"])
    app = (await api.get(f"/api/applications/{app_id}")).json()
    assert app["status"] == "needs_input" and app["review_reason"] == flow.FINISH
    assert [(q["key"], q["finish"]) for q in app["pending"]] == [("captcha", True)]
    assert _status(sql, app_id) == ("needs_input", "manual_apply")
    assert {f["key"]: f["value"] for f in app["fields"]}["email"] == "asha.rao@example.com"
    async with get_sessionmaker()() as session:
        assert [j["id"] for j in await finish.waiting(session)] == [app_id]
        exported = await finish.export(session, app_id)
    assert exported["url"] == "https://example.com/jobs/1/apply"
    assert exported["files"]["resume"]["path"] == "resume.pdf"
    assert exported["answers"]["email"] == "asha.rao@example.com"

    resp = await api.post(f"/api/applications/{app_id}/finished")
    assert resp.status_code == 200 and resp.json()["status"] == "applied"
    assert _status(sql, app_id) == ("applied", "applied")
    assert events[-2:] == [
        ("application/answered", {"application_id": app_id}),
        ("application/submitted", {"application_id": app_id}),
    ]
    assert (await api.post(f"/api/applications/{app_id}/finished")).status_code == 409


PUZZLE_PAGE = """<!doctype html><html><body><h1>Apply</h1><form onsubmit="return false">
<input name="first"><input name="last"><input name="email" type="email">
<input name="resume" type="file"><input name="linkedin">
<select name="hear"><option></option><option>LinkedIn</option><option>Friend</option></select>
<div class="g-recaptcha">I'm not a robot</div>
<button id="send" style="margin-top:40px;width:200px;height:60px"
 onclick="document.body.innerHTML='<h1>Thank you for applying!</h1>'">Submit</button>
</form></body></html>"""


async def test_finish_now_inside_jap_shows_the_form_and_sends_on_my_click(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient, events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    """A7 (PRD 1.44): Finish now opens the filled form in a browser on JAP's server and the
    panel shows it live, with no computer set up. My click on its Submit button goes to
    that browser; JAP sees the confirmation, keeps a screenshot and the job is Applied."""
    import asyncio

    from pipeline.apply import live

    _fake_form(monkeypatch, FORM, captcha=True)
    app_id = await _prepare(setup["listing"])
    page_file = setup["data"] / "puzzle.html"
    page_file.write_text(PUZZLE_PAGE)
    sql.execute(
        "UPDATE application SET jd_snapshot = jd_snapshot || jsonb_build_object('apply_url', "
        "%s::text) WHERE id = %s",
        (page_file.as_uri(), app_id),
    )
    url = f"/api/applications/{app_id}/live"
    assert (await api.get(url)).json()["state"] == "none"
    monkeypatch.setattr(live, "MAX_LIVE", 0)
    assert (await api.post(url)).json()["error"]["code"] == "busy"
    monkeypatch.setattr(live, "MAX_LIVE", 2)

    started = (await api.post(url)).json()
    assert started["state"] in ("loading", "ready") and started["width"] == live.WIDTH
    for _ in range(150):
        if (await api.get(url)).json()["state"] != "loading":
            break
        await asyncio.sleep(0.2)
    state = (await api.get(url)).json()
    assert state["state"] == "ready", state
    shot = await api.get(f"{url}/frame", params={"after": 0})
    assert shot.status_code == 200 and shot.content[:2] == b"\xff\xd8"
    assert int(shot.headers["X-Live-Seq"]) >= 1
    page = live.LIVE[app_id].page
    assert page is not None
    assert await page.input_value('[name="email"]') == "asha.rao@example.com"

    box = await page.locator("#send").bounding_box()
    assert box is not None
    x, y = box["x"] + 20, box["y"] + 20
    for kind in ("down", "up"):
        assert (
            await api.post(f"{url}/input", json={"kind": kind, "x": x, "y": y})
        ).status_code == 204
    for _ in range(50):
        if (await api.get(url)).json()["state"] == "sent":
            break
        await asyncio.sleep(0.2)
    assert (await api.get(url)).json()["state"] == "sent"
    app = (await api.get(f"/api/applications/{app_id}")).json()
    assert app["status"] == "applied" and app["has_screenshot"]
    assert events[-1] == ("application/submitted", {"application_id": app_id})
    assert (await api.post(url)).status_code == 409  # Applied: nothing to finish
    assert (await api.post(f"{url}/input", json={"kind": "down"})).status_code == 409


async def test_finish_now_opens_the_form_on_the_computer_i_pick(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient, events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    """A7 (PRD 1.43): each computer is added in Settings and gets its own key, shown once.
    Finish now asks the helper on the computer I pick; the helper calls /api/helper over
    HTTPS with its key and no session, takes each press once, gets the resume itself, and
    its confirmation screenshot makes the job Applied. A key never reads another computer's
    job, and a removed computer's key stops working."""
    import base64

    import api.helper as helper_api
    from main import app as asgi

    async def instant(_: float) -> None:
        return None

    monkeypatch.setattr(helper_api, "_wait", instant)
    _fake_form(monkeypatch, FORM, captcha=True)
    app_id = await _prepare(setup["listing"])
    assert (await api.get("/api/finish-helpers")).json() == []
    resp = await api.post("/api/finish-helpers", json={"name": "Lenovo"})
    assert resp.status_code == 201
    lenovo = resp.json()
    assert lenovo["key"].startswith("jap_fh_") and lenovo["connected"] is False
    assert lenovo["key"] not in str(sql.execute("SELECT * FROM finish_helper").fetchall())
    mac = (await api.post("/api/finish-helpers", json={"name": "Mac"})).json()
    listed = (await api.get("/api/finish-helpers")).json()
    assert [h["name"] for h in listed] == ["Lenovo", "Mac"] and "key" not in listed[0]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi), base_url="http://test"
    ) as pc:  # a computer's helper: no session, only its key

        def key(h: dict[str, Any]) -> dict[str, str]:
            return {"Authorization": f"Bearer {h['key']}", "X-JAP-Platform": "windows"}

        assert (await pc.post("/api/helper/poll")).status_code == 401
        me = (await pc.get("/api/helper/me", headers=key(lenovo))).json()
        assert me["name"] == "Lenovo" and me["open"] == [] and me["ui_url"]
        bad = {"Authorization": "Bearer jap_fh_nope"}
        assert (await pc.post("/api/helper/poll", headers=bad)).status_code == 401
        assert (await pc.get("/api/finish-helpers")).status_code == 401

        resp = await api.post(
            f"/api/applications/{app_id}/finish-now", json={"helper_id": lenovo["id"]}
        )
        assert resp.status_code == 200 and resp.json()["finish_helper_id"] == lenovo["id"]
        assert resp.json()["finish_requested_at"] and resp.json()["finish_opened_at"] is None
        # Meant for the Lenovo: the Mac's helper does not take it.
        assert (await pc.post("/api/helper/poll", headers=key(mac))).json()["open"] == []
        polled = (await pc.post("/api/helper/poll", headers=key(lenovo))).json()
        assert [j["id"] for j in polled["open"]] == [app_id] and polled["open"][0]["company"]
        assert polled["name"] == "Lenovo"
        assert (await pc.post("/api/helper/poll", headers=key(lenovo))).json()["open"] == []
        seen = {h["name"]: h for h in (await api.get("/api/finish-helpers")).json()}
        assert seen["Lenovo"]["connected"] and seen["Lenovo"]["platform"] == "windows"

        form = f"/api/helper/applications/{app_id}/form"
        assert (await pc.get(form, headers=key(mac))).status_code == 404
        exported = (await pc.get(form, headers=key(lenovo))).json()
        assert base64.b64decode(exported["files"]["resume"]["content"]) == b"%PDF-1.4 resume"
        assert exported["answers"]["email"] == "asha.rao@example.com"
        app = (await api.get(f"/api/applications/{app_id}")).json()
        assert app["finish_requested_at"] is None and app["finish_opened_at"]

        # A press for any computer goes to the first helper that asks.
        await api.post(f"/api/applications/{app_id}/finish-now")
        polled = (await pc.post("/api/helper/poll", headers=key(mac))).json()
        assert [j["id"] for j in polled["open"]] == [app_id]
        assert (await pc.get(form, headers=key(lenovo))).status_code == 404

        # A press no computer takes within 15 minutes is dropped, never opened hours later.
        await api.post(f"/api/applications/{app_id}/finish-now", json={"helper_id": mac["id"]})
        sql.execute(
            "UPDATE application SET finish_requested_at = now() - interval '16 minutes' "
            "WHERE id = %s",
            (app_id,),
        )
        assert (await api.get(f"/api/applications/{app_id}")).json()["finish_requested_at"] is None
        assert (await pc.post("/api/helper/poll", headers=key(mac))).json()["open"] == []

        await api.post(f"/api/applications/{app_id}/finish-now", json={"helper_id": mac["id"]})
        await pc.post("/api/helper/poll", headers=key(mac))
        done = f"/api/helper/applications/{app_id}/done"
        png = base64.b64encode(b"\x89PNG\r\n\x1a\nconfirmation").decode()
        assert finish.save_shot(app_id, "not base64!") is None
        bad_done = await pc.post(done, headers=key(lenovo), json={"screenshot_png_base64": png})
        assert bad_done.status_code == 404
        ok = await pc.post(done, headers=key(mac), json={"screenshot_png_base64": png})
        assert ok.status_code == 204
        app = (await api.get(f"/api/applications/{app_id}")).json()
        assert app["status"] == "applied" and app["has_screenshot"]
        assert events[-1] == ("application/submitted", {"application_id": app_id})
        assert (await api.post(f"/api/applications/{app_id}/finish-now")).status_code == 409

        # Removing a computer ends its key at once.
        assert (await api.delete(f"/api/finish-helpers/{mac['id']}")).status_code == 204
        assert (await pc.post("/api/helper/poll", headers=key(mac))).status_code == 401
        gone = await api.post(
            f"/api/applications/{app_id}/finish-now", json={"helper_id": mac["id"]}
        )
        assert gone.status_code == 404


async def test_a_puzzle_is_emailed_once_and_reminded_once(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient,
) -> None:  # fmt: skip
    """A8 (PRD 1.42): a job waiting on a puzzle is emailed when it starts waiting and once
    more a day later, through the usual mailbox; never once it is sent, and never with my
    answers in it."""
    from pipeline import alerts

    _fake_form(monkeypatch, FORM, captcha=True)
    app_id = await _prepare(setup["listing"])
    aid = uuid.UUID(app_id)
    async with get_sessionmaker()() as session:
        assert await flow.is_finish(session, app_id)
        mail = await alerts.puzzle_alert(session, aid)
        assert mail is not None and mail.to == "asha.rao@example.com"
        assert mail.subject.startswith("JAP: finish this one yourself: ")
        assert "Finish now" in mail.body and f"?listing={setup['listing']}" in mail.body
        assert "+91" not in mail.body and "linkedin.com" not in mail.body
        await alerts.mark_puzzle_sent(session, aid, reminder=False)
        assert await alerts.puzzle_alert(session, aid) is None
        reminder = await alerts.puzzle_alert(session, aid, reminder=True)
        assert reminder is not None and reminder.body.startswith("Still waiting since ")
        await alerts.mark_puzzle_sent(session, aid, reminder=True)
        assert await alerts.puzzle_alert(session, aid, reminder=True) is None

    assert (await api.post(f"/api/applications/{app_id}/finished")).status_code == 200
    async with get_sessionmaker()() as session:
        assert await alerts.puzzle_alert(session, aid) is None  # sent: nothing to finish
        await alerts.mark_puzzle_sent(session, aid, reminder=False)  # Applied stays frozen


async def test_a_puzzle_at_submit_is_finish_yourself(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient,
) -> None:  # fmt: skip
    """A puzzle that shows only once the form is filled in (or after Submit) stops the
    attempt at Finish yourself, with Submit free to press again."""
    _fake_form(monkeypatch, FORM)
    app_id = await _prepare(setup["listing"])

    async def puzzle(*args: Any, **kwargs: Any) -> SubmitResult:
        return SubmitResult(confirmed=False, screenshot=False, clicked=True, rejected=True,
                            captcha=True, error="CAPTCHA")  # fmt: skip

    monkeypatch.setattr(flow, "submit_form", puzzle)
    assert (await api.post(f"/api/applications/{app_id}/approve")).status_code == 200
    async with get_sessionmaker()() as session:
        assert await flow.submit(session, app_id) == {"status": "needs_input"}
    assert _status(sql, app_id) == ("needs_input", "manual_apply")
    row = sql.execute(
        "SELECT submit_started_at, review_reason FROM application WHERE id = %s", (app_id,)
    ).fetchone()
    assert row == (None, flow.FINISH)


async def test_approve_submits_once_and_freezes(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient, events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    _fake_form(monkeypatch, FORM)
    app_id = await _prepare(setup["listing"])
    calls: list[dict[str, Any]] = []

    def write_shot(shot: Path) -> None:
        shot.parent.mkdir(parents=True, exist_ok=True)
        shot.write_bytes(b"png")

    async def fake_submit(
        url: str, fields: list[FormField], answers: dict[str, str], files: dict[str, Any],
        shot: Path, trace: Path, get_code: Any = None,
    ) -> SubmitResult:  # fmt: skip
        calls.append({"url": url, "answers": answers, "files": sorted(files)})
        write_shot(shot)
        return SubmitResult(confirmed=True, screenshot=True, clicked=True)

    monkeypatch.setattr(flow, "submit_form", fake_submit)
    async with get_sessionmaker()() as session:
        with pytest.raises(flow.Stop):  # not approved yet: submit refuses
            await flow.submit(session, app_id)
    assert calls == []

    resp = await api.post(f"/api/applications/{app_id}/approve")
    assert resp.status_code == 200 and resp.json()["status"] == "applying"
    assert events[-1] == ("application/approved", {"application_id": app_id})
    async with get_sessionmaker()() as session:
        assert await flow.submit(session, app_id) == {"status": "applied"}
    assert calls[0]["url"] == "https://example.com/jobs/1/apply"
    assert calls[0]["files"] == ["resume"]
    assert calls[0]["answers"]["email"] == "asha.rao@example.com"
    assert _status(sql, app_id) == ("applied", "applied")

    detail = (await api.get(f"/api/listings/{setup['listing']}")).json()
    assert detail["apply_blocked"] == "The job is applied"
    app = detail["application"]
    assert (
        app["submitted_at"]
        and app["has_screenshot"]
        and app["resume"]["original_name"] == "Asha-Rao.pdf"
    )
    shot = await api.get(f"/api/files/screenshot/{app_id}")
    assert shot.status_code == 200 and shot.content == b"png"
    with pytest.raises(psycopg.errors.RaiseException):  # A2: frozen after submit
        sql.execute("UPDATE application SET answers = '{}' WHERE id = %s", (app_id,))
    assert (await api.post(f"/api/listings/{setup['listing']}/apply")).status_code == 409
    assert (await api.post(f"/api/listings/{setup['listing']}/skip")).status_code == 409

    # Reposted under a new id, the job joins the same listing (one per company and role)
    # and becomes its primary posting: still Applied, and a run does not pick it.
    sql.execute(
        "INSERT INTO posting (source, external_id, watched_board_id, listing_id, company_name_raw,"
        " title_raw, posting_url, apply_url, description_html, description_text,"
        " description_hash, raw_payload) SELECT source, '1-repost', watched_board_id, listing_id,"
        " company_name_raw, title_raw, posting_url || '?r', apply_url || '?r', description_html,"
        " description_text, 'h2', '{}' FROM posting WHERE listing_id = %s",
        (setup["listing"],),
    )
    sql.execute(
        "UPDATE listing SET primary_posting_id = (SELECT id FROM posting WHERE external_id ="
        " '1-repost') WHERE id = %s",
        (setup["listing"],),
    )
    run = (await api.post("/api/runs", json={"mode": "find_and_apply"})).json()
    async with get_sessionmaker()() as session:
        assert await flow.pick(session, run["id"]) == []
    sql.execute("UPDATE listing SET status = 'not_applied' WHERE id = %s", (setup["listing"],))
    async with get_sessionmaker()() as session:  # even if its status were reset somehow
        assert await flow.why_not(session, uuid.UUID(setup["listing"])) == (
            "You already applied for this job"
        )
        assert await flow.pick(session, run["id"]) == []


async def test_submit_never_presses_twice(
    setup: dict[str, Any],
    sql: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_form(monkeypatch, FORM)
    app_id = await _prepare(setup["listing"])
    sql.execute(
        "UPDATE application SET status = 'applying', submit_started_at = now() WHERE id = %s",
        (app_id,),
    )

    async def must_not_run(*args: Any) -> SubmitResult:
        raise AssertionError("pressed Submit again")

    monkeypatch.setattr(flow, "submit_form", must_not_run)
    async with get_sessionmaker()() as session:
        assert await flow.submit(session, app_id) == {"status": "failed"}
    row = sql.execute("SELECT error FROM application WHERE id = %s", (app_id,)).fetchone()
    assert row is not None and str(row[0]).startswith("Submit outcome unknown")
    assert _status(sql, app_id) == ("failed", "failed")


async def test_sending_off_never_opens_the_form(
    setup: dict[str, Any],
    sql: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H4: test has JAP_SUBMIT_ENABLED=false, so nothing is ever sent from there."""
    _fake_form(monkeypatch, FORM)
    app_id = await _prepare(setup["listing"])
    sql.execute("UPDATE application SET status = 'applying' WHERE id = %s", (app_id,))
    settings = get_settings()
    monkeypatch.setattr(settings, "jap_submit_enabled", False)
    monkeypatch.setattr(settings, "jap_env", "test")

    async def must_not_run(*args: Any) -> SubmitResult:
        raise AssertionError("opened the form with sending off")

    monkeypatch.setattr(flow, "submit_form", must_not_run)
    async with get_sessionmaker()() as session:
        assert await flow.submit(session, app_id) == {"status": "failed"}
    row = sql.execute(
        "SELECT error, submit_started_at FROM application WHERE id = %s", (app_id,)
    ).fetchone()
    assert row == ("Sending is off in test: nothing was sent", None)


async def test_unconfirmed_submit_fails_and_unpressed_submit_retries(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient,
) -> None:  # fmt: skip
    _fake_form(monkeypatch, FORM)
    app_id = await _prepare(setup["listing"])
    sql.execute("UPDATE application SET status = 'applying' WHERE id = %s", (app_id,))

    async def not_clicked(*args: Any) -> SubmitResult:
        return SubmitResult(confirmed=False, screenshot=False, clicked=False, error="timeout")

    monkeypatch.setattr(flow, "submit_form", not_clicked)
    async with get_sessionmaker()() as session:
        with pytest.raises(flow.SubmitRetry):
            await flow.submit(session, app_id)
    row = sql.execute(
        "SELECT submit_started_at FROM application WHERE id = %s", (app_id,)
    ).fetchone()
    assert row == (None,)  # safe to retry: Submit was never pressed

    async def unconfirmed(*args: Any) -> SubmitResult:
        return SubmitResult(confirmed=False, screenshot=False, clicked=True, error="no thanks page")

    monkeypatch.setattr(flow, "submit_form", unconfirmed)
    async with get_sessionmaker()() as session:
        assert await flow.submit(session, app_id) == {"status": "failed"}
    detail = (await api.get(f"/api/listings/{setup['listing']}")).json()
    assert detail["status"] == "failed" and detail["application"]["error"] == "no thanks page"
    assert detail["apply_blocked"] is None and detail["application"]["submit_pressed"]
    # Submit may have gone through: Retry and Apply now ask me to check first.
    retry = await api.post(f"/api/applications/{app_id}/retry")
    assert retry.status_code == 409 and retry.json()["error"]["code"] == "submit_maybe_sent"
    again = await api.post(f"/api/listings/{setup['listing']}/apply")
    assert again.status_code == 409 and again.json()["error"]["code"] == "submit_maybe_sent"
    retry = await api.post(f"/api/applications/{app_id}/retry", json={"checked": True})
    assert retry.status_code == 202


async def test_a_refused_submit_was_not_sent_and_retries_freely(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch,
    api: httpx.AsyncClient,
) -> None:  # fmt: skip
    _fake_form(monkeypatch, FORM)
    app_id = await _prepare(setup["listing"])
    sql.execute("UPDATE application SET status = 'applying' WHERE id = %s", (app_id,))

    async def refused(*args: Any) -> SubmitResult:
        return SubmitResult(
            confirmed=False, screenshot=True, clicked=True, rejected=True, error="Refused"
        )

    monkeypatch.setattr(flow, "submit_form", refused)
    async with get_sessionmaker()() as session:
        assert await flow.submit(session, app_id) == {"status": "failed"}
    app = (await api.get(f"/api/applications/{app_id}")).json()
    assert app["status"] == "failed" and not app["submit_pressed"]
    assert (await api.post(f"/api/applications/{app_id}/retry")).status_code == 202


async def test_cap_and_gap(setup: dict[str, Any], sql: psycopg.Connection[Any]) -> None:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        assert await flow.wait_before_submit(session, now) is None
    other = _listing(sql, "Platform Engineer", ext="2")
    sql.execute(
        "INSERT INTO application (listing_id, posting_id, status, mode, resume_version_id,"
        " submitted_at) SELECT id, primary_posting_id, 'applied', 'review', %s, %s"
        " FROM listing WHERE id = %s",
        (setup["resume"], now - timedelta(seconds=10), other),
    )
    async with get_sessionmaker()() as session:
        until = await flow.wait_before_submit(session, now)
    assert until is not None and abs((until - now).total_seconds() - 20) < 1  # 30 s apart (A1)
    sql.execute("UPDATE profile SET daily_cap = 1")
    async with get_sessionmaker()() as session:
        until = await flow.wait_before_submit(session, now)
        picked_room = await flow.applied_today(session, now)
    assert until is not None and until > now + timedelta(minutes=1)  # tomorrow
    assert picked_room == 1


async def test_find_and_apply_picks_within_the_cap(
    setup: dict[str, Any], sql: psycopg.Connection[Any], api: httpx.AsyncClient,
    events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    _listing(sql, "Platform Engineer", ext="2")
    skipped = _listing(sql, "Data Engineer", ext="3")
    sql.execute("UPDATE listing SET status = 'skipped' WHERE id = %s", (skipped,))
    run = (await api.post("/api/runs", json={"mode": "find_and_apply"})).json()
    assert run["mode"] == "find_and_apply"
    async with get_sessionmaker()() as session:
        picked = await flow.pick(session, run["id"])
    assert len(picked) == 2 and skipped not in picked
    sql.execute("UPDATE profile SET daily_cap = 1")
    async with get_sessionmaker()() as session:
        assert len(await flow.pick(session, run["id"])) == 1
    scoped = await api.post(
        "/api/runs", json={"mode": "find_and_apply", "roles": ["Platform Engineer"]}
    )
    assert scoped.json()["id"] == run["id"]  # merged into the queued run
    sql.execute("UPDATE profile SET daily_cap = 20")
    sql.execute('UPDATE run SET scope = \'{"roles": ["Platform Engineer"]}\'')
    async with get_sessionmaker()() as session:
        only = await flow.pick(session, run["id"])
    assert len(only) == 1


async def test_automatic_mode_picks_only_at_or_above_the_skills_bar(
    setup: dict[str, Any], sql: psycopg.Connection[Any], api: httpx.AsyncClient,
    events: list[tuple[str, dict[str, Any]]],
) -> None:  # fmt: skip
    """F6: Automatic mode applies on its own only at or above the bar (60% of my required
    skills by default). A job below it, or with Skills not stated, stays Not applied on the
    list; Review mode, and a profile with no required skills, are not held back."""
    at_bar = setup["listing"]  # 3 of 5 = 60%
    # Four companies, so the two-a-company limit of Automatic mode (V3) holds nothing back.
    below = _listing(sql, "Platform Engineer", ext="2", company="Beta")  # 2 of 5 = 40%
    unknown = _listing(sql, "Data Engineer", ext="3", company="Gamma")  # Skills not stated
    full = _listing(sql, "Site Reliability Engineer", ext="4", company="Delta")
    sql.execute("UPDATE profile SET must_have_skills = '{a,b,c,d,e}'")
    for listing, skills in ((at_bar, "{a,b,c}"), (below, "{a,b,x}"), (full, "{a,b,c,d,e,f}")):
        sql.execute("UPDATE listing SET skills = %s WHERE id = %s", (skills, listing))
    async with get_sessionmaker()() as session:
        await refilter(session, Criteria(target_roles=("Engineer",), match_rule=(("role",),),
                                         must_have_skills=("a", "b", "c", "d", "e")))  # fmt: skip
        await session.commit()
    pcts = dict(sql.execute("SELECT id::text, required_pct FROM listing").fetchall())
    assert pcts == {at_bar: 60, below: 40, unknown: None, full: 100}
    run = (await api.post("/api/runs", json={"mode": "find_and_apply"})).json()

    async def picked() -> set[str]:
        async with get_sessionmaker()() as session:
            return set(await flow.pick(session, run["id"]))

    everything = {at_bar, below, unknown, full}
    assert await picked() == everything  # Review mode: I read each one first, no bar
    sql.execute("UPDATE profile SET apply_mode = 'automatic'")
    assert await picked() == {at_bar, full}  # at the bar counts; below and unknown wait
    sql.execute("UPDATE profile SET auto_apply_min_skills = 61")
    assert await picked() == {full}
    sql.execute("UPDATE profile SET auto_apply_min_skills = 40")
    assert await picked() == {at_bar, below, full}
    sql.execute("UPDATE profile SET auto_apply_min_skills = 0")  # the bar turned off
    assert await picked() == everything
    sql.execute("UPDATE profile SET auto_apply_min_skills = 60, must_have_skills = '{}'")
    assert await picked() == everything  # no required skills: nothing to measure
    # The jobs held back are untouched: still listed, Not applied, and I can apply by hand.
    sql.execute("UPDATE profile SET must_have_skills = '{a,b,c,d,e}'")
    assert await picked() == {at_bar, full}
    rows = sql.execute("SELECT status::text, matched IS NOT NULL FROM listing").fetchall()
    assert rows == [("not_applied", True)] * 4
    by_hand = await api.post(f"/api/listings/{below}/apply")
    assert by_hand.status_code == 202
    assert events[-1] == ("listing/apply.requested", {"listing_id": below, "run_id": None})


async def test_find_only_run_joins_upgrade_to_find_and_apply(
    db: str, api: httpx.AsyncClient, events: list[tuple[str, dict[str, Any]]]
) -> None:
    first = (await api.post("/api/runs", json={"mode": "find_only"})).json()
    second = (await api.post("/api/runs", json={"mode": "find_and_apply"})).json()
    assert second["id"] == first["id"] and second["mode"] == "find_and_apply"


async def test_apply_needs_a_resume(
    db: str, sql: psycopg.Connection[Any], api: httpx.AsyncClient
) -> None:
    _profile(sql)
    listing = _listing(sql)
    resp = await api.post(f"/api/listings/{listing}/apply")
    assert resp.status_code == 409 and "resume" in resp.json()["error"]["message"]


async def test_confirmation_email_once(
    setup: dict[str, Any],
    sql: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_form(monkeypatch, FORM)
    app_id = await _prepare(setup["listing"])
    sql.execute(
        "UPDATE application SET status = 'applied', submitted_at = now() WHERE id = %s", (app_id,)
    )
    async with get_sessionmaker()() as session:
        mail = await notify.build(session, uuid.UUID(app_id))
    assert mail is not None
    assert mail.subject == "Applied: Backend Engineer at Acme"
    assert mail.to == "asha.rao@example.com"
    assert "Original posting: https://example.com/jobs/1" in mail.body
    assert f"/?listing={setup['listing']}" in mail.body and "Status: Applied" in mail.body

    sent: list[notify.Mail] = []

    async def fake_send(m: notify.Mail) -> None:
        sent.append(m)

    monkeypatch.setattr(notify, "send", fake_send)
    from functions.notify_applied import mark_step, send_step

    assert await send_step(app_id) is True
    await mark_step(app_id)
    assert await send_step(app_id) is False  # E2: exactly once
    assert len(sent) == 1
    row = sql.execute("SELECT email_sent_at FROM application WHERE id = %s", (app_id,)).fetchone()
    assert row is not None and row[0] is not None  # E3, and allowed on a frozen row


@pytest.mark.usefixtures("openrouter_writer")
async def test_out_of_credits_asks_the_model_once_per_form(
    setup: dict[str, Any], sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 402 won't clear by asking again for the next question on the same form."""
    other = FormField("proud", "What are you most proud of?", "textarea", True, max_chars=600)
    _fake_form(monkeypatch, [*FORM, WHY, other])
    calls: list[dict[str, Any]] = []

    async def broke(api_key: str, body: dict[str, Any], wait_s: float = 0) -> Any:
        calls.append(body)
        raise client.OutOfCredits(client.OUT_OF_CREDITS)

    monkeypatch.setattr(client, "chat", broke)
    app_id = await _prepare(setup["listing"])
    assert _status(sql, app_id)[0] == "needs_input"
    assert len(calls) == 1 and calls[0]["max_tokens"] == 700  # 600 chars // 3 + 500
    row = sql.execute(
        "SELECT pending_questions FROM application WHERE id = %s", (app_id,)
    ).fetchone()
    assert row is not None
    assert [q["key"] for q in row[0]] == ["why", "proud"]
    assert all("out of credits" in q["reason"] for q in row[0])
