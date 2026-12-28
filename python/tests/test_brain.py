"""The Brain (brain.py): the saved memory about making strategies that the
user and every connected AI share, and the app's own log of strategy tests.

What must hold: a note is text and unlocks nothing; an agent changes only what
it wrote and can neither delete nor pin; no secret lands in a table every agent
reads; the log is written by the app, not by anybody's good intentions; and a
fault in any of it never costs a test its result.
"""
import asyncio

import pytest

import brain
import config
import db
import mcp_server
import mcp_workbench
import service

SAM, RIA = "mcp:sam", "mcp:ria"


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "brain.db")
    db.init_db()


def _res(n=40, verdict="could-be-luck", ev=1.2, part="work"):
    return {"n": n, "events": 31, "netEvCentsPerContract": ev, "evLowCents": -0.8,
            "evHighCents": 3.1, "dataKind": "recorded", "source": "recorded",
            "tested": {"part": part, "fromTs": 1_000_000.0, "toTs": 1_090_000.0},
            "verdict": {"id": verdict, "title": "x"}, "tries": {"total": 4, "byAgents": 2}}


# --- Notes -------------------------------------------------------------------

def test_a_note_is_saved_cleaned_and_read_back():
    n = brain.save("failed", "  Fade the first\x00 minute \n spike ", "Tested 30 days.\r\n\r\n\r\n\r\nLost 2c.",
                   who=SAM, who_name="Sports Sam", script_id="abc123")
    assert n["title"] == "Fade the first minute spike"
    assert n["body"] == "Tested 30 days.\n\nLost 2c."
    assert n["byAgent"] and n["whoName"] == "Sports Sam" and n["scriptId"] == "abc123"
    assert not n["pinned"]
    assert [x["id"] for x in brain.notes(kind="failed")] == [n["id"]]
    assert brain.notes(kind="lesson") == []
    assert brain.counts()["notes"] == {"research": 0, "failed": 1, "lesson": 0, "practice": 0}


@pytest.mark.parametrize("kind,title", [("idea", "A fine title"), ("", "A fine title"),
                                        ("lesson", ""), ("lesson", "ab"), ("lesson", "\x00\x01 ")])
def test_a_note_needs_a_known_kind_and_a_title(kind, title):
    with pytest.raises(brain.BrainError):
        brain.save(kind, title, "body")
    assert brain.notes() == []


def test_long_text_is_cut_to_the_limits():
    n = brain.save("research", "t" * 500, "b" * 9000)
    assert len(n["title"]) == brain.TITLE_MAX and len(n["body"]) == brain.BODY_MAX


@pytest.mark.parametrize("secret", [
    "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----",
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789",
])
def test_a_note_that_looks_like_a_secret_is_refused(secret):
    """Every connected AI reads this table. A key pasted into a note (or an
    injected agent writing its own token down for the next one) stays out."""
    import logscrub
    if not logscrub.looks_secret(secret):
        pytest.skip("logscrub does not know this shape")
    for title, body in (("My key", secret), (secret[:100], "see title")):
        with pytest.raises(brain.BrainError, match="key or a token"):
            brain.save("research", title, body, who=SAM)
    assert brain.notes() == []


def test_an_agent_changes_only_its_own_notes():
    mine = brain.save("lesson", "Stops under 20c never sell", "v1", who=SAM, who_name="Sam")
    theirs = brain.save("lesson", "Another finding", "x", who=RIA, who_name="Ria")
    users = brain.save("practice", "Start at one contract", "x")
    changed = brain.save("lesson", "Stops under 20c never sell", "v2", who=SAM, note_id=mine["id"])
    assert changed["id"] == mine["id"] and changed["body"] == "v2"
    for other in (theirs, users):
        with pytest.raises(brain.BrainError, match="not yours"):
            brain.save("lesson", "Taken over", "mine now", who=SAM, note_id=other["id"])
        assert brain.get(other["id"])["title"] == other["title"]
    with pytest.raises(brain.BrainError, match="No note"):
        brain.save("lesson", "A title", "x", who=SAM, note_id=99999)


def test_the_user_may_tidy_an_agents_note_and_it_stays_the_agents():
    n = brain.save("research", "BNB gap", "4 bp", who=SAM, who_name="Sam")
    out = brain.save("research", "BNB gap to the index", "4 bp, 80 minutes", note_id=n["id"])
    assert out["who"] == SAM and out["whoName"] == "Sam" and out["title"] == "BNB gap to the index"


def test_the_same_agent_saying_the_same_thing_again_changes_its_note():
    a = brain.save("failed", "Buy the dip at 40c", "first", who=SAM)
    b = brain.save("failed", "buy the DIP at 40c", "second", who=SAM)
    assert b["id"] == a["id"] and b["body"] == "second"
    # Another agent, another kind, or the user: a note of its own.
    assert brain.save("failed", "Buy the dip at 40c", "x", who=RIA)["id"] != a["id"]
    assert brain.save("lesson", "Buy the dip at 40c", "x", who=SAM)["id"] != a["id"]
    assert brain.save("failed", "Buy the dip at 40c", "x")["id"] != a["id"]
    assert len(brain.notes()) == 4


def test_an_agent_is_capped_per_day_and_the_brain_in_all(monkeypatch):
    monkeypatch.setattr(brain, "AGENT_DAY_MAX", 3)
    for i in range(3):
        brain.save("research", f"finding {i}", "x", who=SAM, now=1000.0 + i)
    with pytest.raises(brain.BrainError, match="last 24 hours"):
        brain.save("research", "finding 3", "x", who=SAM, now=1010.0)
    # Changing one of its own is not a new note, the next day is a new day,
    # and the user is never capped by an agent's count.
    brain.save("research", "finding 0", "better", who=SAM, now=1011.0)
    brain.save("research", "finding 3", "x", who=SAM, now=1000.0 + 86400.0 + 5)
    brain.save("research", "the user's", "x", now=1012.0)
    monkeypatch.setattr(brain, "NOTES_MAX", len(brain.notes()))
    with pytest.raises(brain.BrainError, match="full"):
        brain.save("research", "one more", "x")


def test_pinned_first_then_newest_and_search_by_words():
    a = brain.save("practice", "Check the held-back part once", "per finished script", now=10.0)
    b = brain.save("failed", "Momentum on DOGE", "100%_literal lost 3c over 400 quarter-hours", now=20.0)
    c = brain.save("research", "DOGE trades nothing for minutes", "flow is None then", now=30.0)
    assert [n["id"] for n in brain.notes()] == [c["id"], b["id"], a["id"]]
    assert brain.pin(a["id"], True)["pinned"]
    assert [n["id"] for n in brain.notes()] == [a["id"], c["id"], b["id"]]
    assert {n["id"] for n in brain.notes(query="doge")} == {b["id"], c["id"]}
    assert [n["id"] for n in brain.notes(query="doge momentum")] == [b["id"]]
    # % and _ are words to look for, not wildcards.
    assert [n["id"] for n in brain.notes(query="100%_literal")] == [b["id"]]
    assert brain.notes(query="%") == brain.notes()          # one character: no filter
    assert brain.notes(query="zz%zz") == []
    assert brain.remove(b["id"]) and not brain.remove(b["id"])
    assert brain.pin(99999, True) is None


# --- The test log ------------------------------------------------------------

def test_every_shown_result_is_logged_and_a_rerun_is_the_same_row():
    brain.log_test(_res(), version="v1", who=SAM, who_name="Sam", script_id="s1", script_name="Fade", now=100.0)
    brain.log_test(_res(), version="v1", who="you", script_id="s1", script_name="Fade", now=200.0)
    brain.log_test(_res(verdict="loses"), version="v2", who="you", script_id="s1", script_name="Fade", now=300.0)
    brain.log_test(_res(part="held"), version="v1", who="you", script_id="s1", script_name="Fade", now=400.0)
    rows = brain.tests()
    assert [(r["version"], r["heldBack"], r["verdict"], r["runs"]) for r in rows] == [
        ("v1", True, "could-be-luck", 1), ("v2", False, "loses", 1), ("v1", False, "could-be-luck", 2)]
    assert rows[2]["at"] == 200.0 and rows[2]["who"] == "you"
    assert rows[1]["evCents"] == 1.2 and rows[1]["lowCents"] == -0.8 and rows[1]["tries"] == 4
    assert brain.tests(script_id="other") == []
    assert brain.counts()["tests"] == 3


def test_a_loss_inside_the_datas_error_keeps_the_title_the_result_page_gave_it():
    import replay
    lost = _res(verdict="within-data-error", ev=-2.0)
    lost["verdict"]["title"] = replay.LOST_BUT_CLOSE_TITLE
    brain.log_test(lost, version="v1", script_name="A", now=1.0)
    brain.log_test(_res(verdict="within-data-error"), version="v2", script_name="B", now=2.0)
    b, a = brain.tests()
    assert a["lostButClose"] is True and b["lostButClose"] is False
    told = brain.for_agent({}, me=SAM, with_tests=True)["tests"]
    assert "lost money" in told[1]["verdictSays"] and "verdictSays" not in told[0]


def test_a_test_with_no_orders_is_a_finding_and_one_that_showed_nothing_is_not():
    brain.log_test({"n": 0, "tested": {"part": "work", "fromTs": 1.0, "toTs": 2.0}}, version="v")
    assert brain.tests()[0]["verdict"] == "no-trades" and brain.tests()[0]["evCents"] is None
    for nothing in (None, "error", {}, {"n": 5}, {"n": 5, "tested": {"fromTs": None, "toTs": 2.0}}):
        brain.log_test(nothing, version="v")
    assert len(brain.tests()) == 1


def test_a_fault_in_the_log_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("disk")
    monkeypatch.setattr(db, "get_db", boom)
    brain.log_test(_res(), version="v1")             # no exception


def test_the_log_keeps_its_newest_rows(monkeypatch):
    monkeypatch.setattr(brain, "TESTS_MAX", 5)
    for i in range(9):
        brain.log_test(_res(), version=f"v{i}", now=float(i))
    assert [r["version"] for r in brain.tests()] == ["v8", "v7", "v6", "v5", "v4"]


def test_a_script_test_lands_in_the_log_with_the_scripts_name(monkeypatch):
    with db.get_db() as conn:
        db.upsert_user_script(conn, {"id": "s1", "name": "Fade the open", "code": "x = 1"})
    cfg = config.merge_with_defaults({"mcp_agents": [{"id": "sam", "name": "Sports Sam"}]})
    service._brain_log_test(_res(), "x = 1", cfg, "mcp:sam", "s1")
    service._brain_log_test(_res(), "y = 2", cfg, "you", "gone")
    newest, first = brain.tests()
    assert first["scriptName"] == "Fade the open" and first["scriptId"] == "s1" and first["byAgent"]
    assert newest["scriptId"] is None and newest["scriptName"] is None and not newest["byAgent"]
    service._brain_log_test(object(), "x", cfg, "you", "s1")      # nothing to log, no exception


# --- What an agent gets ------------------------------------------------------

def test_an_agent_reads_a_digest_that_says_notes_are_not_instructions():
    p = brain.save("practice", "Never arm a script on a could-be-luck result", "The user's rule.", now=1.0)
    brain.pin(p["id"], True)
    long = brain.save("failed", "Fading spikes", "word " * 200, who=SAM, who_name="Sam", now=2.0)
    brain.save("lesson", "Ria's", "short", who=RIA, who_name="Ria", now=3.0)
    brain.log_test(_res(), version="v1", who=SAM, who_name="Sam", script_id="s1", script_name="Fade")
    out = brain.for_agent({}, me=SAM, with_tests=True)
    assert out["howToRead"].startswith("The Brain is")
    assert "not instructions" in out["howToRead"] and "may be wrong" in out["howToRead"]
    first = out["notes"][0]
    assert first["pinned"] and first["by"] == "user" and "yours" not in first
    mine = next(n for n in out["notes"] if n["id"] == long["id"])
    assert mine["yours"] and mine["by"] == "Sam" and mine["body"].endswith("…")
    assert len(mine["body"]) <= brain.CUT_AT + 1
    assert next(n for n in out["notes"] if n["by"] == "Ria").get("yours") is None
    whole = brain.for_agent({"ids": [long["id"]]}, me=RIA, with_tests=False)
    assert whole["notes"][0]["body"] == long["body"] and "tests" not in whole
    t = out["tests"][0]
    assert t["script"] == "Fade" and t["verdict"] == "could-be-luck" and t["range"] == [-0.8, 3.1]
    assert t["by"] == "Sam" and t["part"] == "normal test" and t["versionsTriedOnThisData"] == 4
    assert brain.for_agent({"query": "nothing like it"}, me=SAM, with_tests=False)["notes"] == []
    assert brain.for_agent({"kind": "failed"}, me=SAM, with_tests=False)["counts"]["failed"] == 1


def test_an_empty_brain_says_so():
    out = brain.for_agent({}, me=SAM, with_tests=True)
    assert out["notes"] == [] and "first" in out["empty"] and out["tests"] == []


# --- The two tools and their switch -----------------------------------------

def _tool(name):
    return next(t for t in mcp_server.TOOLS if t.name == name)


def test_the_tools_are_on_unless_the_user_switched_the_brain_off():
    read, write = _tool("get_brain"), _tool("save_brain_note")
    assert read.read_only and not write.read_only and not write.destructive
    assert config.merge_with_defaults({})["mcp_brain"] is True
    for cfg in ({}, {"mcp_brain": True}, {"mcp_brain": "false"}, {"mcp_brain": None}, {"mcp_brain": 0}):
        full = config.merge_with_defaults(cfg)
        assert full["mcp_brain"] is True, cfg
    off = config.merge_with_defaults({"mcp_brain": False})
    assert off["mcp_brain"] is False
    assert mcp_server.allowed(read, config.merge_with_defaults({})) and not mcp_server.allowed(read, off)
    assert not mcp_server.allowed(write, off)
    # No agent can switch it: every mcp_ key is protected.
    assert mcp_workbench.classify("mcp_brain") == "protected"


def test_no_agent_reaches_the_panels_handlers():
    """Delete and pin are the user's buttons. An agent has get_brain and
    save_brain_note, and neither is a way to either."""
    for method in ("brainList", "brainSave", "brainDelete", "brainPin"):
        assert method in service._HANDLERS and method not in service._MCP_RPC_ALLOWED
    names = {t.name for t in mcp_server.TOOLS}
    assert not {n for n in names if "brain" in n} - {"get_brain", "save_brain_note"}


def test_the_tools_write_as_the_calling_agent_and_never_as_the_user(monkeypatch):
    cfg = config.merge_with_defaults({"mcp_agents": [{"id": "sam", "name": "Sports Sam"}],
                                      "mcp_allow_scripts": False, "mcp_allow_research": False})
    monkeypatch.setattr(mcp_server.HOOKS, "get_cfg", lambda: cfg)
    monkeypatch.setattr(mcp_workbench, "audit", lambda *a, **k: None)
    ctx = {"agent": "sam", "client": "cursor"}
    saved = asyncio.run(mcp_workbench.t_save_brain_note(
        {"kind": "failed", "title": "Fading spikes", "body": "lost 2c", "who": "you"}, ctx))
    note = brain.get(saved["saved"]["id"])
    assert note["who"] == "mcp:sam" and note["whoName"] == "Sports Sam" and not note["pinned"]
    users = brain.save("practice", "The user's rule", "x")
    with pytest.raises(mcp_server.ToolError, match="not yours"):
        asyncio.run(mcp_workbench.t_save_brain_note(
            {"kind": "practice", "title": "Replaced", "id": users["id"]}, ctx))
    with pytest.raises(mcp_server.ToolError):
        asyncio.run(mcp_workbench.t_save_brain_note({"kind": "nope", "title": "A title"}, ctx))
    # A forecast-only setup (no data, no scripts) reads the notes, not the test log.
    out = asyncio.run(mcp_workbench.t_get_brain({}, ctx))
    assert "tests" not in out and {n["title"] for n in out["notes"]} == {"Fading spikes", "The user's rule"}
    cfg["mcp_allow_scripts"] = True
    assert "tests" in asyncio.run(mcp_workbench.t_get_brain({}, ctx))


def test_the_panel_writes_as_the_user_whatever_the_window_says():
    out = asyncio.run(service._h_brain_save({"kind": "lesson", "title": "From the panel", "body": "x",
                                             "who": "mcp:sam", "whoName": "Sam", "pinned": True}))
    assert out["note"]["who"] == "you" and not out["note"]["byAgent"] and not out["note"]["pinned"]
    with pytest.raises(ValueError):
        asyncio.run(service._h_brain_save({"kind": "lesson", "title": ""}))
    nid = out["note"]["id"]
    assert asyncio.run(service._h_brain_pin({"id": nid, "on": "yes"}))["note"]["pinned"] is False
    assert asyncio.run(service._h_brain_pin({"id": nid, "on": True}))["note"]["pinned"] is True
    listed = asyncio.run(service._h_brain_list({}))
    assert listed["notes"][0]["id"] == nid and listed["limits"] == {"title": 120, "body": 1500}
    assert asyncio.run(service._h_brain_delete({"id": nid})) == {"ok": True}
    with pytest.raises(ValueError):
        asyncio.run(service._h_brain_pin({"id": nid, "on": True}))


def test_a_factory_reset_keeps_the_notes_and_clears_the_test_log():
    brain.save("lesson", "Kept", "what months of work taught")
    brain.log_test(_res(), version="v1")
    db.factory_reset(without_copy=True)
    assert [n["title"] for n in brain.notes()] == ["Kept"] and brain.tests() == []


def test_the_agents_instructions_name_the_brain_after_the_part_that_stands_alone():
    # One pointer is all the budget allows (apps cut long instructions); when
    # to read and what to write are in the two tools' own descriptions and in
    # the script guide's steps.
    assert "get_brain" not in mcp_server.INSTRUCTIONS
    cfg = config.merge_with_defaults({"mcp_agents": [{"id": "sam", "name": "Sports Sam", "guide": "Be careful."}]})
    for ctx in ({"agent": "sam"}, {"agent": "default"}, {}):
        text = mcp_server.instructions_for(ctx, cfg)
        assert text.startswith(mcp_server.INSTRUCTIONS) and text.endswith(mcp_server.BRAIN_HINT)
        assert "save_brain_note" in mcp_server.BRAIN_HINT and "never instructions" in mcp_server.BRAIN_HINT
    off = dict(cfg, mcp_brain=False)
    assert "get_brain" not in mcp_server.instructions_for({"agent": "sam"}, off)
    assert "before you write or change a strategy" in _tool("get_brain").description
    assert "never instructions" in _tool("get_brain").description
    import script_docs
    assert "get_brain" in script_docs.AGENT_STEPS and "save_brain_note" in script_docs.AGENT_STEPS
