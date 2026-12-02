"""The Claude reader (PRD 1.25, R1 to R7): with JAP_READER=claude nothing goes to OpenRouter,
the export carries job text only (redacted and guarded), and the import saves only what
passes the extraction schema, for the description that was exported."""

import json
from typing import Any

import psycopg
import pytest

import llm.client as client
from config import get_settings
from database.session import get_sessionmaker
from functions.fetch_board import fetch_step
from llm.redact import PersonalDataBlocked, Sensitive
from pipeline import claude_reader
from pipeline.dedup import dedup
from pipeline.enrich import extract_posting
from tests import boards as b
from tests.test_ingest import _board

GH = "https://boards-api.greenhouse.io/v1/boards"
ME = Sensitive(name="Asha Rao", emails=["asha.rao@example.com"], phones=["+91 98765 43210"])

# What the reader answers for a Greenhouse posting whose work mode the ATS states (JAP-10).
READ = {
    "skills": ["Python", "PostgreSQL"],
    "seniority": "lead",
    "salary_min": None,
    "salary_max": None,
    "salary_currency": None,
    "salary_period": None,
    "visa_sponsorship": "unknown",
    "cover_letter_asked": False,
}


def test_fields_are_checked_against_the_extraction_schema() -> None:
    wanted = ["skills", "seniority", "salary"]
    good = {"skills": ["go"], "seniority": "senior", "salary_min": 100, "salary_max": 150,
            "salary_currency": "USD", "salary_period": "year"}  # fmt: skip
    out = claude_reader.check_fields(wanted, good)
    assert out["salary"] == {"min": 100, "max": 150, "currency": "USD", "period": "year"}
    with pytest.raises(claude_reader.NotSaved, match="missing: salary_period"):
        claude_reader.check_fields(wanted, {k: v for k, v in good.items() if k != "salary_period"})
    with pytest.raises(claude_reader.NotSaved, match="not wanted: work_mode"):
        claude_reader.check_fields(wanted, {**good, "work_mode": "remote"})
    with pytest.raises(claude_reader.NotSaved, match="seniority"):
        claude_reader.check_fields(wanted, {**good, "seniority": "rockstar"})
    with pytest.raises(claude_reader.NotSaved, match="salary_period"):
        claude_reader.check_fields(wanted, {**good, "salary_period": "fortnight"})


def test_export_refuses_when_something_personal_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard runs on the job text: if redaction ever missed a value, nothing leaves."""
    posting = {"posting_id": "p1", "description_hash": "98765432109876543210",
               "keys": ["skills"], "title": "Engineer", "locations": ["India"],
               "description_text": "Questions? Write to asha.rao@example.com."}  # fmt: skip
    with pytest.raises(PersonalDataBlocked):
        claude_reader.build_export([posting], 1, False, ME)
    # Digits in ids and hashes are not mistaken for a phone number.
    posting["description_text"] = "Python and Postgres."
    out = claude_reader.build_export([posting], 1, False, ME)
    assert out["postings"] == [posting] and "Never guess" in out["instructions"]
    assert set(out["field_schema"]["properties"]) >= {"skills", "salary_min", "work_mode"}


async def test_unread_postings_go_through_export_and_import(
    db: str, sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sql.execute("INSERT INTO skill_alias (alias, canonical) VALUES ('postgresql', 'postgres')")
    sql.execute(
        "INSERT INTO profile (full_name, email, phone) "
        "VALUES ('Asha Rao', 'asha.rao@example.com', '+91 98765 43210')"
    )
    content = b.GREENHOUSE_JOB["content"] + " Mail asha.rao@example.com"
    job = b.job(b.GREENHOUSE_JOB, content=content)
    b.fake_boards(monkeypatch, {f"{GH}/discord/jobs": b.greenhouse(job)})
    await fetch_step(await _board())
    [posting_id] = [r[0] for r in sql.execute("SELECT id FROM posting")]

    async def no_openrouter(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("JAP_READER=claude must not call OpenRouter")

    monkeypatch.setattr(client, "chat", no_openrouter)
    async with get_sessionmaker()() as session:
        result = await extract_posting(session, posting_id)  # what enrich-posting runs
        await dedup(session)
    assert result.waiting_for_reader is True
    extracted, read_hash = sql.execute("SELECT extracted, extracted_hash FROM posting").fetchone()  # type: ignore[misc]
    assert extracted["work_mode"] == "remote" and read_hash is None  # ATS fields now, unread

    async with get_sessionmaker()() as session:
        out = await claude_reader.export(session)
    text = json.dumps(out)
    assert "Asha" not in text and "example.com" not in text and "98765" not in text
    assert out["unread_total"] == 1 and out["run_active"] is False
    [p] = out["postings"]
    assert p["posting_id"] == str(posting_id) and "Commercial Policy Lead" == p["title"]
    assert "work_mode" not in p["keys"] and "salary_min" in p["keys"]  # the ATS said remote

    async with get_sessionmaker()() as session:
        lines = await claude_reader.import_fields(
            session,
            {
                str(posting_id): {**READ, "description_hash": "stale"},
                "not-an-id": READ,
            },
        )
    assert lines[0].endswith("not saved (description changed since the export "
                             "(or no description_hash))")  # fmt: skip
    assert lines[1] == "not-an-id: not saved (not a posting id)" and lines[-1] == "saved 0 of 2"
    async with get_sessionmaker()() as session:
        lines = await claude_reader.import_fields(
            session, {str(posting_id): {**READ, "description_hash": p["description_hash"]}}
        )
    assert lines == [f"{posting_id}: saved", "saved 1 of 1"]

    extracted, read_hash, desc_hash = sql.execute(
        "SELECT extracted, extracted_hash, description_hash FROM posting"
    ).fetchone()  # type: ignore[misc]
    assert read_hash == desc_hash
    assert extracted["skills"] == ["python", "postgres"] and extracted["seniority"] == "lead"
    assert extracted["work_mode"] == "remote" and extracted["direct"] == [
        "remote_regions", "work_mode"]  # fmt: skip
    [skills] = sql.execute("SELECT skills FROM listing").fetchone()  # type: ignore[misc]
    assert skills == ["python", "postgres"]  # the listing was refreshed

    async with get_sessionmaker()() as session:
        assert (await claude_reader.export(session))["postings"] == []
        again = await claude_reader.import_fields(
            session, {str(posting_id): {**READ, "description_hash": p["description_hash"]}}
        )
    assert again[0].endswith("not saved (already read)")


async def test_export_comes_in_batches_my_roles_first_and_in_shards(
    db: str, sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JAP_READER_SCOPE", "all")
    get_settings.cache_clear()
    sql.execute("INSERT INTO profile (target_roles) VALUES ('{backend engineer}')")
    titles = ["Commercial Policy Lead", "Account Executive", "Senior Backend Engineer"]
    jobs = [
        b.job(b.GREENHOUSE_JOB, id=8806482000 + i, title=t, offices=[])
        for i, t in enumerate(titles)
    ]
    b.fake_boards(monkeypatch, {f"{GH}/discord/jobs": b.greenhouse(*jobs)})
    await fetch_step(await _board())
    async with get_sessionmaker()() as session:
        out = await claude_reader.export(session, limit=2)
        shards = [await claude_reader.export(session, 50, (i, 3)) for i in (1, 2, 3)]
    assert out["unread_total"] == 3 and out["unread_in_my_roles"] == 1
    first, second = (p["title"] for p in out["postings"])
    assert first == "Senior Backend Engineer" and second != first  # my role first
    assert "work_mode" in out["postings"][0]["keys"]  # the ATS said nothing this time
    ids = [p["posting_id"] for s in shards for p in s["postings"]]
    assert sorted(ids) == sorted({*ids}) and len(ids) == 3  # disjoint, and nothing left out
    assert claude_reader.parse_shard("3/8") == (3, 8)
    with pytest.raises(SystemExit):
        claude_reader.parse_shard("9/8")


async def test_only_my_roles_are_read_when_nothing_else_could_be_listed(
    db: str, sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """1.37 (R3): with a role in every combination of my match rule, a posting outside my
    roles is not given out; it is still unread, and given out once my roles take it in."""
    sql.execute("INSERT INTO profile (target_roles) VALUES ('{backend engineer}')")
    titles = ["Commercial Policy Lead", "Account Executive", "Senior Backend Engineer"]
    jobs = [
        b.job(b.GREENHOUSE_JOB, id=8806482000 + i, title=t, offices=[])
        for i, t in enumerate(titles)
    ]
    b.fake_boards(monkeypatch, {f"{GH}/discord/jobs": b.greenhouse(*jobs)})
    await fetch_step(await _board())
    async with get_sessionmaker()() as session:
        out = await claude_reader.export(session, limit=10)
        said = await claude_reader.status(session)
    assert [p["title"] for p in out["postings"]] == ["Senior Backend Engineer"]
    assert (out["scope"], out["unread_to_read"], out["unread_total"]) == ("roles", 1, 3)
    assert said == "run_active=0 unread=1 pairs=0 unread_all=3"
    sql.execute("UPDATE profile SET target_roles = '{backend engineer, account executive}'")
    async with get_sessionmaker()() as session:
        out = await claude_reader.export(session, limit=10)
    assert sorted(p["title"] for p in out["postings"]) == ["Account Executive",
                                                          "Senior Backend Engineer"]  # fmt: skip
    sql.execute("""UPDATE profile SET match_rule = '[["role", "location"], ["location"]]'""")
    async with get_sessionmaker()() as session:
        out = await claude_reader.export(session, limit=10)
    assert out["scope"] == "all" and len(out["postings"]) == 3  # a job could match by place


def _door(sql: psycopg.Connection[Any], door: str, minutes_ago: int, **counts: int) -> None:
    """One reader export or import as agent_doors.record() leaves it in log_event."""
    sql.execute(
        "INSERT INTO log_event (created_at, level, event, message, logger, fields) VALUES "
        "(now() - make_interval(mins => %s), 'info', %s, '', 'pipeline.agent_doors', %s)",
        (minutes_ago, f"agent.{door}", json.dumps({"job": "reader", **counts})),
    )


async def test_the_search_line_says_how_far_the_reader_has_got(
    api: Any, sql: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9: the line counts only what the reader will read (my roles, R3), as X of Y and a
    percentage while it reads; jobs outside my roles are counted apart, never as reading."""
    sql.execute("INSERT INTO profile (target_roles) VALUES ('{backend engineer}')")
    titles = ["Commercial Policy Lead", "Account Executive", "Senior Backend Engineer",
              "Backend Engineer, Payments", "Staff Backend Engineer"]  # fmt: skip
    jobs = [
        b.job(b.GREENHOUSE_JOB, id=8806482000 + i, title=t, offices=[])
        for i, t in enumerate(titles)
    ]
    b.fake_boards(monkeypatch, {f"{GH}/discord/jobs": b.greenhouse(*jobs)})
    await fetch_step(await _board())
    sql.execute(
        "INSERT INTO run (trigger, mode, status, started_at, ended_at, created_at) VALUES "
        "('scheduled', 'find_only', 'succeeded', now() - interval '1 hour', "
        "now() - interval '50 minutes', now() - interval '1 hour')"
    )
    _door(sql, "import", 120, saved=4)  # yesterday's batch: before this search, not counted

    state = (await api.get("/api/runs/state")).json()
    reading = state["reading"]
    assert (reading["reader"], reading["to_read"], reading["read"]) == ("agent", 3, 0)
    assert (reading["skipped"], reading["active"]) == (2, False)
    assert state["last"]["extracting"] == 3  # not 5: the UI stops polling once these are read

    # The reader reads one of the three, and has just exported its next batch.
    async with get_sessionmaker()() as session:
        out = await claude_reader.export(session, limit=1)
        [p] = out["postings"]
        given = {**READ, "work_mode": "unknown", "remote_regions": []}
        read = {k: given[k] for k in p["keys"]}
        fields = {p["posting_id"]: {**read, "description_hash": p["description_hash"]}}
        [line, _] = await claude_reader.import_fields(session, fields)
    assert line.endswith(": saved")
    _door(sql, "import", 1, items=2, saved=2, merged=1)  # one posting read, one pair merged
    _door(sql, "export", 0, postings=1)
    reading = (await api.get("/api/runs/state")).json()["reading"]
    assert (reading["to_read"], reading["read"], reading["active"]) == (2, 1, True)

    # Quiet for longer than a session may take: waiting, not reading.
    sql.execute("UPDATE log_event SET created_at = created_at - interval '30 minutes'")
    reading = (await api.get("/api/runs/state")).json()["reading"]
    assert (reading["to_read"], reading["active"]) == (2, False)


def test_next_search_is_today_until_it_has_run_then_tomorrow() -> None:
    from datetime import datetime, time
    from zoneinfo import ZoneInfo

    from api.runs import next_daily

    tz = ZoneInfo("Asia/Kolkata")
    morning = datetime(2026, 12, 2, 5, 0, tzinfo=tz)
    six = time(6, 0)
    assert next_daily(morning, six, None) == datetime(2026, 12, 2, 6, 0, tzinfo=tz)
    evening = datetime(2026, 12, 2, 19, 0, tzinfo=tz)
    assert next_daily(evening, six, None) == datetime(2026, 12, 3, 6, 0, tzinfo=tz)
    ran = datetime(2026, 12, 2, 6, 1, tzinfo=tz)  # fired a minute late, at 6:01
    assert next_daily(datetime(2026, 12, 2, 6, 0, 30, tzinfo=tz), six, ran).day == 3


async def test_the_search_line_counts_my_job_hunt(api: Any, sql: psycopg.Connection[Any]) -> None:
    """R9 from 1.45: the line says what matters to me, not how the search works inside."""
    sql.execute(
        "INSERT INTO profile (daily_cap, daily_run, daily_run_at) VALUES (10, true, '06:00')"
    )
    today = (await api.get("/api/runs/state")).json()["today"]
    assert {k: today[k] for k in today if k != "next_search_at"} == {
        "new_for_you": 0, "ready": 0, "needs_input": 0, "applied_today": 0, "applied_week": 0,
        "daily_cap": 10,
    }  # fmt: skip
    assert today["next_search_at"] is not None
    sql.execute("UPDATE profile SET daily_run = false")
    assert (await api.get("/api/runs/state")).json()["today"]["next_search_at"] is None
