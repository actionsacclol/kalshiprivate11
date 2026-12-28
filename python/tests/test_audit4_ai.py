"""Audit round 5: the AI brain (Analyse, Autopilot) and the forecast scoreboard.

Each test names the finding it closes and what happened before the fix.
No provider is called: the Anthropic and OpenAI SDKs are the real ones on an
httpx2.MockTransport, the other four go through ai_providers._TRANSPORT, and
the Autopilot loops replay scripted replies.
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import time
import types
from types import SimpleNamespace as NS

import httpx
import httpx2
import pytest

import ai_analyst as ai
import ai_providers as ap
import autopilot
import db
import forecast_ledger as fl
import mcp_server
from config import merge_with_defaults


def run(coro):
    return asyncio.run(coro)


GOOD = {"summary": "s", "fairValueCents": 41, "fairValueLowCents": 33,
        "fairValueHighCents": 49, "verdict": "cheap", "confidence": "medium"}


def _detail(**market):
    m = {"ticker": "KXRAIN-26", "title": "Will it rain?", "yesBid": 40, "yesAsk": 44,
         "midCents": 42, "status": "active"}
    m.update(market)
    return {"market": m, "fetchedAt": "2026-12-25T12:00:00Z"}


# ── The two SDK providers, real SDKs, mocked wire ───────────────────────────

def _anthropic_msg(content, stop="end_turn", out=300):
    return {"id": "msg_1", "type": "message", "role": "assistant",
            "model": "claude-opus-5-6", "content": content, "stop_reason": stop,
            "stop_sequence": None, "usage": {"input_tokens": 1200, "output_tokens": out}}


def _openai_resp(text, status="completed"):
    out = [] if text is None else [{
        "type": "message", "id": "m1", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "annotations": [], "text": text}]}]
    r = {"id": "resp_1", "object": "response", "created_at": 0, "model": "gpt-6.2-sol",
         "status": status, "parallel_tool_calls": False, "tool_choice": "auto",
         "tools": [], "output": out,
         "usage": {"input_tokens": 1000, "output_tokens": 16000, "total_tokens": 17000,
                   "input_tokens_details": {"cached_tokens": 0},
                   "output_tokens_details": {"reasoning_tokens": 16000}}}
    if status == "incomplete":
        r["incomplete_details"] = {"reason": "max_output_tokens"}
    return r


@pytest.fixture
def wire(monkeypatch):
    """The real SDKs on a mock transport. Set st["anthropic"] / st["openai"]
    to the JSON to answer with; st["sent"] collects the request bodies."""
    st = {"anthropic": _anthropic_msg([{"type": "text", "text": json.dumps(GOOD)}]),
          "openai": _openai_resp(json.dumps(GOOD)), "sent": []}

    def handler(request):
        st["sent"].append(json.loads(request.content or b"{}"))
        if request.url.path.endswith("/messages"):
            return httpx2.Response(200, json=st["anthropic"])
        if request.url.path.endswith("/responses"):
            return httpx2.Response(200, json=st["openai"])
        return httpx2.Response(404, json={"error": {"message": "no route"}})

    real = ap.counted_client
    monkeypatch.setattr(ap, "counted_client", lambda timeout, transport=None:
                        real(timeout, transport=httpx2.MockTransport(handler)))
    monkeypatch.setattr(ap, "_note", lambda *a, **k: None)
    monkeypatch.setattr(ai, "_read_key", lambda p: "sk-test")
    monkeypatch.setattr(ai, "has_key", lambda p: True)
    return st


# ── The other four, on ai_providers' own transport ──────────────────────────

class Router:
    def __init__(self):
        self.routes, self.requests = {}, []

    def on(self, method, path, body, status=200):
        self.routes[(method, path)] = (status, body)

    def __call__(self, request):
        self.requests.append(request)
        hit = self.routes.get((request.method, request.url.path))
        if hit is None:
            return httpx.Response(404, json={"error": f"no route {request.url.path}"})
        status, body = hit
        if isinstance(body, list):
            body = body.pop(0) if len(body) > 1 else body[0]
        return httpx.Response(status, json=body)

    def bodies(self, path):
        return [json.loads(r.content or b"{}") for r in self.requests if r.url.path == path]


OR_CHAT = "/api/v1/chat/completions"
LMS_CHAT = "/v1/chat/completions"
OLLAMA_CHAT = "/api/chat"
GEMINI_CHAT = "/v1beta/models/gemini-3.8-flash:generateContent"


@pytest.fixture
def net(monkeypatch):
    r = Router()
    monkeypatch.setattr(ap, "_TRANSPORT", httpx.MockTransport(r))
    ap._LISTED.clear()
    keys = {"openrouter": "k-openrouter", "gemini": "k-gemini"}
    monkeypatch.setattr(ai, "_read_key", lambda p: keys.get(p))
    monkeypatch.setattr(ai, "has_key", lambda p: p in keys)
    r.on("GET", "/api/v0/models", {"data": [
        {"id": "qwen2.5-7b-instruct", "type": "llm", "state": "loaded",
         "loaded_context_length": 32768, "max_context_length": 32768}]})
    r.on("POST", "/api/show", {"capabilities": ["completion", "tools"]})
    r.on("GET", "/api/v1/models", {"data": [
        {"id": "google/gemini-3.8-flash", "supported_parameters": ["tools"],
         "context_length": 1048576, "top_provider": {"max_completion_tokens": 65536}}]})
    yield r
    ap._LISTED.clear()


# ── Autopilot with scripted Claude replies ──────────────────────────────────

def _usage(i=1000, o=200):
    return NS(input_tokens=i, output_tokens=o, cache_creation_input_tokens=0,
              cache_read_input_tokens=0)


def _text(t):
    return NS(type="text", text=t)


def _tool_use(name="get_status", uid="t1"):
    return NS(type="tool_use", name=name, input={}, id=uid)


class FakeAnthropic:
    script: list = []
    calls: list = []

    def __init__(self, **kw):
        self.messages = self

    def create(self, **kw):
        FakeAnthropic.calls.append(kw)
        if not FakeAnthropic.script:
            return NS(content=[_text("done")], stop_reason="end_turn", usage=_usage())
        return FakeAnthropic.script.pop(0)


def _clean_db():
    db.init_db()
    with db.get_db() as conn:
        for t in ("autopilot_runs", "ai_forecasts", "mcp_orders"):
            conn.execute(f"DELETE FROM {t}")


@pytest.fixture
def pilot(monkeypatch):
    _clean_db()
    mcp_server._hits.clear()
    st = {"cfg": {"autopilot_enabled": True, "mcp_trade_mode": "off",
                  "ai_provider": "anthropic", "ai_model": "claude-opus-5-6"}}
    mcp_server.configure(get_cfg=lambda: merge_with_defaults(dict(st["cfg"])),
                         is_authed=lambda: False, emit=None, rpc=None,
                         submit=None, cancel=None, notify_phone=None)
    monkeypatch.setattr(ai, "has_key", lambda p: True)
    monkeypatch.setattr(ai, "_read_key", lambda p: "sk-test")
    fake = types.ModuleType("anthropic")
    fake.Anthropic = FakeAnthropic
    fake.APIError = type("APIError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    FakeAnthropic.script, FakeAnthropic.calls = [], []
    autopilot.STATE.running = False
    autopilot.STATE.last_error = None
    return st


def _go(st, trigger="manual"):
    return run(autopilot.run_once(merge_with_defaults(dict(st["cfg"])), trigger))


@pytest.fixture
def ledger():
    _clean_db()
    yield
    with db.get_db() as conn:
        conn.execute("DELETE FROM ai_forecasts")


# ═══ ai-brain-1: a cited answer keeps its fair value ════════════════════════

_CITED = [
    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search",
     "input": {"query": "rain forecast"}},
    {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": [
        {"type": "web_search_result", "url": "https://example.org/poll", "title": "Poll",
         "encrypted_content": "abc", "page_age": None}]},
    {"type": "text", "text": '{"summary": "Forecasters give '},
    {"type": "text", "text": "a 60% chance of an inch", "citations": [
        {"type": "web_search_result_location", "url": "https://example.org/poll",
         "title": "Poll", "encrypted_index": "idx", "cited_text": "60% chance"}]},
    {"type": "text", "text": '.", "fairValueCents": 62, "fairValueLowCents": 55, '
                             '"fairValueHighCents": 68, "verdict": "cheap"}'},
]


def test_a_cited_answer_split_into_three_text_blocks_keeps_its_fair_value(wire):
    """ai-brain-1. FAILED before: Claude with web search returns every cited
    span as its own text block, and the blocks were joined with a newline.
    The newline landed inside the JSON string, the reply no longer parsed,
    and the analysis came back with no fair value and the raw text."""
    wire["anthropic"] = _anthropic_msg(_CITED)
    res = ai.analyze(_detail(), {"ai_provider": "anthropic", "ai_model": "claude-opus-5-6",
                                 "ai_web_search": True})
    assert res["fairValueCents"] == 62 and res["verdict"] == "cheap"
    assert res["summary"] == "Forecasters give a 60% chance of an inch."
    assert res["raw"] is None
    assert res["citations"] == [{"title": "Poll", "url": "https://example.org/poll"}]


def test_text_blocks_are_one_text_and_a_tool_call_between_them_is_a_line_break():
    """ai-brain-1. FAILED before: there was one rule, a newline between every
    pair of text blocks, whether the API had split one sentence or the model
    had written two things either side of a tool call."""
    assert ai.text_of([_text("Bought "), _text("nothing"), _text(".")]) == "Bought nothing."
    assert ai.text_of([_text("Looking."), _tool_use(), _text("Done.")]) == "Looking.\nDone."
    assert ai.text_of([NS(type="thinking", thinking="..."), _text(" x ")]) == "x"
    assert ai.text_of([]) == "" and ai.text_of(None) == ""


def test_an_autopilot_report_split_into_blocks_reads_as_one_text(pilot):
    """ai-brain-1 (Autopilot). FAILED before: the report read
    "Bought \\nnothing\\n." -- one sentence over three lines."""
    FakeAnthropic.script = [NS(content=[_text("Bought "), _text("nothing"), _text(".")],
                               stop_reason="end_turn", usage=_usage())]
    assert _go(pilot)["ok"]
    assert autopilot.runs(1)[0]["summary"] == "Bought nothing."


# ═══ ai-brain-2: the reply ceiling, and a reply that hit it ═════════════════

def test_the_reply_ceiling_is_16000_for_claude_and_openai(wire):
    """ai-brain-2. FAILED before: 4,000. The ceiling covers a reasoning
    model's thinking too, so a hard market could use all of it before the
    answer began."""
    ai.analyze(_detail(), {"ai_provider": "anthropic", "ai_model": "claude-opus-5-6"})
    ai.analyze(_detail(), {"ai_provider": "openai", "ai_model": "gpt-6.2-sol"})
    assert wire["sent"][0]["max_tokens"] == 16000
    assert wire["sent"][1]["max_output_tokens"] == 16000
    assert autopilot._MAX_TOKENS == 16000


def test_the_reply_ceiling_is_16000_on_openrouter_and_stays_4000_on_this_machine(net):
    """ai-brain-2. FAILED before: OpenRouter was sent 4,000 like a local
    model."""
    ok = {"choices": [{"message": {"role": "assistant", "content": json.dumps(GOOD)},
                       "finish_reason": "stop"}]}
    net.on("POST", OR_CHAT, ok)
    net.on("POST", LMS_CHAT, ok)
    ai.analyze(_detail(), {"ai_provider": "openrouter"})
    assert net.bodies(OR_CHAT)[0]["max_tokens"] == 16000
    # A local model's window is small and the reply is reserved out of it.
    ai.analyze(_detail(), {"ai_provider": "lmstudio"})
    assert net.bodies(LMS_CHAT)[0]["max_tokens"] == 4000


def test_openrouter_is_never_asked_for_more_than_the_model_lists(net):
    """ai-brain-2. A model whose provider allows 4,096 tokens a reply must
    not be sent 16,000 (14 of OpenRouter's tool models allowed less than
    16,000 on 2026-12-25). FAILED before: no such limit was read."""
    ap._LISTED["openrouter"] = (time.time(), [
        ap.ModelInfo(id="small/model", tools=True, max_output=4096),
        ap.ModelInfo(id="big/model", tools=True, max_output=65536),
        ap.ModelInfo(id="unknown/model", tools=True)])
    assert ap._reply_ceiling("openrouter", "small/model") == 4096
    assert ap._reply_ceiling("openrouter", "big/model") == 16000
    assert ap._reply_ceiling("openrouter", "unknown/model") == 16000
    assert ap._reply_ceiling("openrouter", "not/listed") == 16000
    # A small window: the reply gives way to the prompt, down to the 4,000
    # it always was, so a conversation that fitted before still fits.
    ap._LISTED["openrouter"] = (time.time(), [
        ap.ModelInfo(id="narrow/model", tools=True, context=32000, max_output=32000)])
    assert ap._reply_ceiling("openrouter", "narrow/model", 10_000) == 16000
    assert ap._reply_ceiling("openrouter", "narrow/model", 20_000) == 12000
    assert ap._reply_ceiling("openrouter", "narrow/model", 30_000) == 4000
    # ...and the listing is where the limit comes from.
    ap._LISTED.clear()
    net.on("GET", "/api/v1/models", {"data": [
        {"id": "small/model", "supported_parameters": ["tools"],
         "top_provider": {"max_completion_tokens": 4096}},
        {"id": "nolimit/model", "top_provider": {"max_completion_tokens": None}}]})
    got = {m.id: m.max_output for m in ap.list_models("openrouter", fresh=True)}
    assert got == {"small/model": 4096, "nolimit/model": None}


_CUT = {
    "anthropic": lambda wire, net: wire.__setitem__(
        "anthropic", _anthropic_msg([{"type": "thinking", "thinking": "hmm",
                                      "signature": "sig"}], stop="max_tokens", out=16000)),
    "openai": lambda wire, net: wire.__setitem__(
        "openai", _openai_resp(None, status="incomplete")),
    "openrouter": lambda wire, net: net.on("POST", OR_CHAT, {
        "choices": [{"finish_reason": "length",
                     "message": {"role": "assistant", "content": ""}}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 16000}}),
    "gemini": lambda wire, net: net.on("POST", GEMINI_CHAT, {
        "candidates": [{"content": {"role": "model", "parts": []},
                        "finishReason": "MAX_TOKENS"}],
        "usageMetadata": {"promptTokenCount": 900, "thoughtsTokenCount": 16384}}),
    "ollama": lambda wire, net: net.on("POST", OLLAMA_CHAT, {
        "message": {"role": "assistant", "content": ""}, "done": True,
        "done_reason": "length", "prompt_eval_count": 900, "eval_count": 6144}),
}


@pytest.mark.parametrize("provider", list(_CUT))
def test_a_reply_cut_off_before_the_answer_is_an_error_not_a_blank_analysis(provider, request):
    """ai-brain-2. FAILED before: on every provider a reply that ran into its
    length limit with nothing written came back as a finished analysis --
    blank summary, verdict "unclear" -- with nothing to tell it from a model
    that had looked and found nothing to say."""
    # The SDK providers and the httpx ones use different mocks; a test gets
    # the one its provider needs.
    wire = request.getfixturevalue("wire") if provider in ("anthropic", "openai") else None
    net = None if wire else request.getfixturevalue("net")
    _CUT[provider](wire, net)
    with pytest.raises(ai.AiError) as e:
        ai.analyze(_detail(), {"ai_provider": provider})
    msg = str(e.value)
    assert "ran out of output tokens" in msg and "Try again" in msg
    assert ai.CAPS[provider].label in msg


def test_a_cut_off_reply_that_still_holds_the_answer_is_kept(wire):
    """ai-brain-2. The error is for a reply with no answer in it. One that
    reached the limit after its JSON was complete is still an analysis."""
    wire["anthropic"] = _anthropic_msg(
        [{"type": "text", "text": json.dumps(GOOD) + "\nAnd furthermore"}], stop="max_tokens")
    res = ai.analyze(_detail(), {"ai_provider": "anthropic"})
    assert res["fairValueCents"] == 41


def test_a_paused_web_search_with_no_answer_says_so(wire):
    """ai-brain-2. `pause_turn` is Claude's server-side search loop stopping
    at its own limit. FAILED before: shown as a finished, empty analysis."""
    wire["anthropic"] = _anthropic_msg([{"type": "text", "text": "Let me search."}],
                                       stop="pause_turn")
    with pytest.raises(ai.AiError, match="web search"):
        ai.analyze(_detail(), {"ai_provider": "anthropic", "ai_web_search": True})


def test_an_autopilot_turn_cut_off_with_nothing_written_is_a_failed_run(pilot):
    """ai-brain-2 (Autopilot). FAILED before: stop_reason "max_tokens" with
    no text was saved as status "ok" with an empty report. The turn's tokens
    still count against the day."""
    FakeAnthropic.script = [NS(content=[NS(type="thinking", thinking="...")],
                               stop_reason="max_tokens", usage=_usage(2000, 16000))]
    res = _go(pilot)
    assert not res["ok"] and "ran out of output tokens" in res["message"]
    r = autopilot.runs(1)[0]
    assert r["status"] == "error" and "ran out of output tokens" in r["error"]
    assert r["inputTokens"] == 2000 and r["outputTokens"] == 16000


def test_an_autopilot_report_cut_short_says_it_is_unfinished_and_runs_no_half_call(pilot):
    """ai-brain-2 (Autopilot). A turn cut mid-way may hold half a tool call:
    nothing in it is run, and the text is kept with a note. FAILED before:
    the half report was saved as if whole."""
    FakeAnthropic.script = [NS(content=[_text("I looked at three markets and"), _tool_use()],
                               stop_reason="max_tokens", usage=_usage())]
    assert _go(pilot)["ok"]
    r = autopilot.runs(1)[0]
    assert r["status"] == "ok" and r["steps"] == 0
    assert r["summary"].startswith("I looked at three markets and")
    assert "stopped at its length limit" in r["summary"]


def test_an_incomplete_openai_turn_is_a_failed_autopilot_run(pilot, monkeypatch):
    """ai-brain-2 (Autopilot, OpenAI). FAILED before: status "incomplete"
    was never read, so a turn that spent its whole ceiling on reasoning ended
    the run as "ok" with nothing in it."""
    pilot["cfg"].update(ai_provider="openai", ai_model="gpt-6.2-sol")

    class FakeOpenAI:
        def __init__(self, **kw):
            self.responses = self

        def create(self, **kw):
            return NS(status="incomplete", output=[NS(type="reasoning")], output_text="",
                      usage=NS(input_tokens=800, output_tokens=16000))
    fake = types.ModuleType("openai")
    fake.OpenAI = FakeOpenAI
    fake.APIError = type("APIError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "openai", fake)
    res = _go(pilot)
    assert not res["ok"] and "OpenAI: gpt-6.2-sol ran out of output tokens" in res["message"]
    assert autopilot.runs(1)[0]["outputTokens"] == 16000


@pytest.mark.parametrize("provider,path,body", [
    ("gemini", GEMINI_CHAT, {
        "candidates": [{"content": {"role": "model", "parts": []},
                        "finishReason": "MAX_TOKENS"}],
        "usageMetadata": {"promptTokenCount": 900, "thoughtsTokenCount": 16384}}),
    ("ollama", OLLAMA_CHAT, {
        "message": {"role": "assistant", "content": ""}, "done": True,
        "done_reason": "length", "prompt_eval_count": 900, "eval_count": 4000}),
])
def test_a_cut_off_gemini_or_ollama_turn_is_a_failed_autopilot_run(net, pilot, provider,
                                                                   path, body):
    """ai-brain-2 (Autopilot). FAILED before: only the OpenRouter / LM Studio
    loop knew a cut-off turn; on Gemini and Ollama it was an "ok" run with a
    blank report."""
    pilot["cfg"].update(ai_provider=provider, ai_model="")
    net.on("POST", path, body)
    res = _go(pilot)
    assert not res["ok"] and "ran out of output tokens" in res["message"], res
    assert autopilot.runs(1)[0]["status"] == "error"


# ═══ ai-brain-3 / ai-brain-4: models that are listed today ══════════════════

def test_the_openrouter_default_is_a_model_openrouter_still_lists():
    """ai-brain-3. FAILED before: the default was google/gemini-2.5-flash,
    which OpenRouter's public listing no longer had on 2026-12-25, so a new
    user's first Analyse failed on the model the app chose for them."""
    assert ap.DEFAULT_MODEL["openrouter"] == "google/gemini-3.8-flash"
    assert ap.SUGGESTED["openrouter"][0] == ap.DEFAULT_MODEL["openrouter"]
    assert "google/gemini-2.5-flash" not in ap.SUGGESTED["openrouter"]
    # Delisting dated 2027-02-09 on the listing read that day.
    assert "openai/gpt-5" not in ap.SUGGESTED["openrouter"]
    for m in ap.SUGGESTED["openrouter"]:
        assert ap.valid_model("openrouter", m), m


def test_the_current_claude_and_gpt_models_can_be_picked_and_the_old_ones_still_work():
    """ai-brain-4. FAILED before: the lists stopped at Opus 5 / GPT-5.x, so
    the current models could not be chosen (an id outside the list falls back
    to the default)."""
    for m in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"):
        assert ai.normalize_model("anthropic", m) == m
        assert m in ai.PRICING and m in ai._MODERN_SEARCH_MODELS
        assert ai.thinking_args(m) == {"thinking": {"type": "adaptive"}}
    for m in ("gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-6.3-astra"):
        assert ai.normalize_model("openai", m) == m
    # A saved setting is never rewritten.
    for p, m in (("anthropic", "claude-opus-5"), ("anthropic", "claude-haiku-4-5"),
                 ("openai", "gpt-5.5")):
        assert ai.normalize_model(p, m) == m
    # Settings prints the first id of a list as "default".
    for p in ("anthropic", "openai", "openrouter", "gemini"):
        assert ai.MODELS[p][0] == ai.DEFAULT_MODEL[p], p
    assert ai.DEFAULT_MODEL["anthropic"] == "claude-opus-5-6"


def test_prices_are_the_published_ones_for_the_new_models():
    """ai-brain-4. FAILED before: no price for any current Claude model, so
    an analysis on one showed no cost. Haiku 5.5 costs five times as much
    once a prompt passes 100,000 tokens; a cache read costs less on the
    newer models than the flat 10% the run cost assumed."""
    assert ai._cost_usd("claude-opus-5-6", 1_000_000, 1_000_000) == 24.0
    assert ai._cost_usd("claude-sonnet-5-6", 1_000_000, 1_000_000) == 12.0
    assert ai._cost_usd("claude-fable-5-2", 1_000_000, 1_000_000) == 48.0
    assert ai._cost_usd("claude-haiku-5-5", 100_000, 10_000) == 0.015
    assert ai._cost_usd("claude-haiku-5-5", 100_001, 10_000) == pytest.approx(0.075, abs=1e-4)
    # Still no invented number for a model with no price here.
    assert ai._cost_usd("gpt-6.2-sol", 1000, 500) is None
    # Autopilot: 1M cached tokens read back, nothing else.
    assert autopilot._cost("claude-opus-5-6", 0, 0, 0, 1_000_000) == 0.2
    assert autopilot._cost("claude-fable-5-2", 0, 0, 0, 1_000_000) == 0.2
    assert autopilot._cost("claude-opus-5", 0, 0, 0, 1_000_000) == 0.5
    # The whole prompt, cached part included, decides Haiku's long price.
    assert autopilot._cost("claude-haiku-5-5", 10_000, 0, 0, 95_000) == pytest.approx(
        (10_000 + 95_000 * 0.1) / 1e6 * 0.50, abs=1e-4)
    # "Up to about $X a day" is a ceiling, so it uses the long-prompt price.
    assert ai.status({})["prices"]["claude-haiku-5-5"] == {"inPerMTok": 0.50, "outPerMTok": 2.50}


def test_web_search_uses_the_version_each_claude_model_takes(wire):
    """ai-brain-4. The dynamic-filtering search tool needs Claude 4.6 or
    later. FAILED before: the new ids were not known as modern, so they
    would have been sent the 2025 tool."""
    for model, kind in (("claude-opus-5-6", "web_search_20260209"),
                        ("claude-haiku-5-5", "web_search_20260209"),
                        ("claude-haiku-4-5", "web_search_20250305")):
        wire["sent"].clear()
        ai.analyze(_detail(), {"ai_provider": "anthropic", "ai_model": model,
                               "ai_web_search": True})
        assert wire["sent"][0]["model"] == model
        assert wire["sent"][0]["tools"][0]["type"] == kind, model


# ═══ ai-brain-7 / dogfood-8: the drift note ═════════════════════════════════

def test_the_drift_note_is_printed_only_from_one_cent_up():
    """ai-brain-7 / dogfood-8. FAILED before: the note was printed whenever
    the value was not None, and on a calm market it is 0.0 -- so nearly
    every prompt and every agent get_market said the quote and the book
    "disagreed by 0c ... moving faster than a page load"."""
    for calm in (0, 0.0, 0.4, 0.9, None, "x"):
        d = _detail()
        d["quoteDriftCents"] = calm
        assert "disagreed" not in ai.render_market(d), calm
    for moving, shown in ((1, "1c"), (2.5, "2.5c"), (-3, "-3c")):
        d = _detail()
        d["quoteDriftCents"] = moving
        text = ai.render_market(d)
        assert f"disagreed by {shown}" in text and "faster than a page load" in text


# ═══ dogfood-7: a strike ladder ═════════════════════════════════════════════

def _ladder(n=71, live_from=0.70, live_to=0.94):
    """XRP-style ladder: strikes $0.02 apart from $0.02, in Kalshi's order
    (lowest first). Only the rungs near the money have traded."""
    sibs = []
    for i in range(n):
        k = round(0.02 + 0.02 * i, 4)
        live = live_from <= k <= live_to
        sibs.append({
            "ticker": f"KXXRPD-26DEC2505-T{k:.4f}", "title": "XRP price on Dec 25?",
            "yesSubTitle": f"${k:.2f} or above", "status": "active",
            "yesBid": 40 if live else None, "yesAsk": 44 if live else None,
            "lastPrice": 42 if live else None,
            "volume": 120 if live else 0, "volume24h": 20 if live else 0,
            "openInterest": 300 if live else 0})
    return sibs


def test_a_ladder_shows_the_strikes_near_this_one_on_one_line_each():
    """dogfood-7. FAILED before: the first 25 rungs in Kalshi's order, five
    lines each -- 8,000 characters of $0.02-$0.50 strikes nobody had traded
    while this one was $0.82, and neither neighbour was shown."""
    sibs = _ladder()
    me = next(s for s in sibs if s["ticker"].endswith("T0.8200"))
    d = _detail(ticker=me["ticker"])
    d["event"] = {"eventTicker": "KXXRPD-26DEC2505", "title": "XRP price",
                  "siblings": [s for s in sibs if s is not me]}
    text = ai.render_market(d)
    head = next(l for l in text.splitlines() if "sibling market(s)" in l)
    assert head.strip().startswith("70 sibling market(s)") and "nearest strike first" in head
    rungs = [l for l in text.splitlines() if l.startswith("    KXXRPD-")]
    # 13 rungs traded ($0.70 to $0.94), one of them is the market itself.
    assert len(rungs) == 12
    assert "T0.8000" in rungs[0] or "T0.8400" in rungs[0]
    assert {rungs[0].split(" | ")[0].strip()[-7:], rungs[1].split(" | ")[0].strip()[-7:]} \
        == {"T0.8000", "T0.8400"}
    assert all("volume 120" in r and "open interest 300" in r and "yes bid 40c" in r
               for r in rungs)
    assert "T0.0200" not in text and "T0.5000" not in text
    assert "Left out: 58 with no volume and no open interest." in text
    block = text[text.index(head):]
    assert len("\n".join([head] + rungs)) < 2600 and len(block) < 4000


def test_a_long_traded_ladder_says_how_many_rungs_it_left_out():
    """dogfood-7. With more traded rungs than fit, the furthest are cut and
    counted. FAILED before: "N sibling market(s)" and then 25 of them, with
    no word that the rest existed."""
    sibs = _ladder(n=71, live_from=0.0, live_to=2.0)
    me = sibs[40]
    d = _detail(ticker=me["ticker"])
    d["event"] = {"eventTicker": "E", "siblings": [s for s in sibs if s is not me]}
    text = ai.render_market(d)
    rungs = [l for l in text.splitlines() if l.startswith("    KXXRPD-")]
    assert len(rungs) == 25
    mine = ai._ticker_strike(me["ticker"])
    dist = [abs(ai._ticker_strike(r.split(" | ")[0].strip()) - mine) for r in rungs]
    assert dist == sorted(dist) and max(dist) < 0.27
    assert "Left out: 45 more that are further from this strike." in text


def test_an_event_that_is_not_a_ladder_shows_its_most_traded_markets():
    """dogfood-7. Team and name markets have no strike to measure from; they
    come most traded first, and a market nobody trades is still left out."""
    sibs = [{"ticker": f"KXGAME-26DEC25-{t}", "title": "Winner?", "yesSubTitle": t,
             "yesBid": 30, "yesAsk": 33, "lastPrice": 31, "volume": v, "openInterest": v}
            for t, v in (("BOS", 50), ("LAL", 900), ("NYK", 0), ("CHI", 200))]
    sibs[2]["yesAsk"] = None            # nobody trades NYK and nobody offers it
    # Quoted on both sides and never traded, with no volume on the row at all
    # (null is not zero): still a price. FAILED before: left out.
    sibs.append({**sibs[0], "ticker": "KXGAME-26DEC25-DEN", "yesSubTitle": "DEN",
                 "volume": None, "openInterest": None})
    d = _detail(ticker="KXGAME-26DEC25-MIA")
    d["event"] = {"eventTicker": "KXGAME-26DEC25", "siblings": sibs}
    text = ai.render_market(d)
    rungs = [l.split(" | ")[0].strip() for l in text.splitlines() if l.startswith("    KXGAME-")]
    assert rungs == ["KXGAME-26DEC25-LAL", "KXGAME-26DEC25-CHI", "KXGAME-26DEC25-BOS",
                     "KXGAME-26DEC25-DEN"]
    assert "most traded first" in text and "Left out: 1 with no volume" in text


# ═══ ai-usage-1: "ahead" is harder to earn than "behind" ════════════════════

def test_ahead_takes_three_standard_errors_and_a_hundred_events():
    """ai-usage-1. FAILED before: two standard errors at 30 markets said
    "ai-better", read again after every settlement for every agent."""
    v = fl._verdict
    assert v(29, -0.05, 0.001) == "too-few"
    assert v(40, -0.05, 0.001) == "indistinguishable"      # was ai-better
    assert v(99, -0.05, 0.001) == "indistinguishable"
    assert v(100, -0.05, 0.02) == "indistinguishable"      # 2.5 SE: was ai-better
    assert v(100, -0.06, 0.02) == "ai-better"              # 3 SE at 100
    assert v(100, -0.05, 0.0) == "ai-better"               # perfectly consistent
    # Behind is unchanged: two standard errors, from 30.
    assert v(30, 0.05, 0.02) == "market-better"
    assert v(30, 0.03, 0.02) == "indistinguishable"
    assert v(100, 0.0, 0.02) == "indistinguishable"
    sb_keys = fl.scoreboard()
    assert sb_keys["minScored"] == 30 and sb_keys["minScoredAhead"] == 100


def _no_skill_rows(rng, n):
    """A forecaster with exactly the market's skill: both see the truth
    through independent noise of the same size."""
    rows = []
    for i in range(n):
        q = rng.uniform(0.05, 0.95)
        clip = lambda x: min(0.99, max(0.01, x))
        o = 1.0 if rng.random() < q else 0.0
        rows.append({"ticker": f"M-{i}", "outcome": o, "prob_yes": clip(q + rng.gauss(0, 0.08)),
                     "market_mid_cents": round(clip(q + rng.gauss(0, 0.08)) * 100, 1)})
    return rows


def test_a_no_skill_forecaster_read_after_every_settlement_is_rarely_called_ahead():
    """ai-usage-1, as a simulation. FAILED before: read after every settled
    market from 30 to 150, a forecaster no better than the market was called
    "ai-better" at some point in about 11% of histories (here 23 of 200).
    Now it has to pass three standard errors at 100 or more."""
    rng = random.Random(7)
    ever = 0
    for _ in range(200):
        rows = _no_skill_rows(rng, 150)
        if any(fl.score(rows[:k])["verdict"] == "ai-better" for k in range(30, 151)):
            ever += 1
    assert ever <= 4, ever


# ═══ ai-brain-5: the legs of one event are one outcome ══════════════════════

def test_thirty_strikes_of_one_event_are_one_event_not_thirty():
    """ai-brain-5. FAILED before: 30 legs of one ladder gave nPaired 30,
    diffSe 0.0 and the verdict "ai-better" -- from one real-world outcome."""
    legs = [{"ticker": f"KXXRPD-26DEC2505-T{i}", "event_ticker": "KXXRPD-26DEC2505",
             "outcome": 0.0, "prob_yes": 0.05, "market_mid_cents": 10.0} for i in range(30)]
    s = fl.score(legs)
    assert s["n"] == 30 and s["nPaired"] == 1 and s["nPairedMarkets"] == 30
    assert s["verdict"] == "too-few" and s["diffSe"] is None
    assert s["diffMean"] == pytest.approx(0.05 ** 2 - 0.10 ** 2)
    # A row saved before the event was stored: read off the ticker.
    for r in legs:
        r["event_ticker"] = None
    assert fl.score(legs)["nPaired"] == 1
    # 120 such ladders still count as 120 events, each once.
    many = [{**r, "ticker": f"KXE{e}-26DEC25-T{i}", "event_ticker": f"KXE{e}-26DEC25"}
            for e in range(120) for i, r in enumerate(legs[:3])]
    s = fl.score(many)
    assert s["nPaired"] == 120 and s["nPairedMarkets"] == 360 and s["verdict"] == "ai-better"


def test_an_events_legs_are_averaged_and_single_markets_score_as_before():
    """ai-brain-5. One event's legs weigh as one; markets that are each
    their own event give exactly the figures a hand calculation gives."""
    rows = [
        {"ticker": "A-1", "outcome": 1.0, "prob_yes": 0.7, "market_mid_cents": 60},
        {"ticker": "B-1", "outcome": 0.0, "prob_yes": 0.2, "market_mid_cents": 30},
        {"ticker": "EV-X-T1", "event_ticker": "EV-X", "outcome": 1.0, "prob_yes": 0.9,
         "market_mid_cents": 80},
        {"ticker": "EV-X-T2", "event_ticker": "EV-X", "outcome": 0.0, "prob_yes": 0.3,
         "market_mid_cents": 20},
    ]
    s = fl.score(rows)
    d = [0.09 - 0.16, 0.04 - 0.09, ((0.01 - 0.04) + (0.09 - 0.04)) / 2]
    assert s["nPaired"] == 3 and s["n"] == 4
    assert s["diffMean"] == pytest.approx(sum(d) / 3, abs=1e-5)
    assert s["brierMarket"] == pytest.approx((0.16 + 0.09 + 0.04) / 3, abs=1e-4)
    assert s["brierAi"] == pytest.approx((0.09 + 0.04 + 0.01 + 0.09) / 4, abs=1e-4)


def test_a_forecast_is_saved_with_its_event_and_old_rows_get_theirs_when_looked_up(
        ledger, monkeypatch):
    """ai-brain-5. FAILED before: ai_forecasts had no event column at all."""
    import kalshi_api
    fid = fl.record(ticker="KXXRPD-26DEC2505-T0.82", prob_yes=0.4, source="mcp",
                    market={"midCents": 42, "yesBid": 40, "yesAsk": 44,
                            "eventTicker": "kxxrpd-26dec2505"})
    assert fl.get(fid)["event_ticker"] == "KXXRPD-26DEC2505"
    # A row from before the column existed, on a market Kalshi names oddly.
    old = fl.record(ticker="ODDNAME", prob_yes=0.4, source="panel", market={"midCents": 42})
    assert fl.get(old)["event_ticker"] is None

    async def _found(tickers):
        return {"ODDNAME": {"ticker": "ODDNAME", "event_ticker": "KXODD-26", "status": "active"}}
    monkeypatch.setattr(kalshi_api, "fetch_markets_by_tickers", _found)
    run(fl.resolve_pending())
    assert fl.get(old)["event_ticker"] == "KXODD-26"
    assert fl.get(old)["outcome"] is None          # not settled: only the event was filled in
    assert fl.get(fid)["event_ticker"] == "KXXRPD-26DEC2505"


# ═══ ai-usage-2 / ai-brain-14: a mid is a price only on a tight quote ═══════

def test_a_forecast_on_a_wide_quote_is_left_out_of_the_head_to_head_and_counted(ledger):
    """ai-usage-2 / ai-brain-14. FAILED before: the middle of a 2c/40c book
    (21c) was scored as the market's forecast, so an AI saying 4c on thin
    markets "beat the market" in 78% of simulated runs with nothing in it
    that could have been traded."""
    wide = fl.record(ticker="WIDE-1", prob_yes=0.04, source="mcp",
                     market={"midCents": 21.0, "yesBid": 2, "yesAsk": 40})
    tight = fl.record(ticker="TIGHT-1", prob_yes=0.04, source="mcp",
                      market={"midCents": 7.0, "yesBid": 2, "yesAsk": 12})   # 10c: still a price
    legacy = fl.record(ticker="LEGACY-1", prob_yes=0.04, source="mcp",
                       market={"midCents": 21.0})                             # spread unknown
    with db.get_db() as conn:
        conn.execute("UPDATE ai_forecasts SET outcome=0.0")
    sb = fl.scoreboard()
    s = sb["overall"]
    assert s["n"] == 3 and s["nPaired"] == 2 and s["nWideSpread"] == 1
    assert sb["maxSpreadCents"] == 10.0
    by_id = {r["id"]: r for r in sb["recent"]}
    assert by_id[wide]["marketMidCents"] is None and by_id[wide]["wideSpread"] is True
    assert by_id[wide]["brierMarket"] is None and by_id[wide]["brierAi"] == pytest.approx(0.0016)
    assert by_id[tight]["marketMidCents"] == 7.0 and by_id[tight]["wideSpread"] is False
    assert by_id[legacy]["marketMidCents"] == 21.0
    # The quote itself is kept as it was: only the comparison is refused.
    assert fl.get(wide)["market_mid_cents"] == 21.0
    agent = sb["byAgent"][0]
    assert agent["nWideSpread"] == 1 and agent["nPaired"] == 2


def test_the_thin_market_trick_no_longer_earns_a_record():
    """ai-usage-2, the audit's own simulation (sim_wide.py): 40 markets
    quoted 2/40 whose true chance is 4%, the AI says 4c every time. FAILED
    before: "ai-better" in 78% of runs. Now none of them is compared."""
    rng = random.Random(3)
    rows = [{"ticker": f"THIN-{i}", "outcome": 1.0 if rng.random() < 0.04 else 0.0,
             "prob_yes": 0.04, "market_mid_cents": 21.0, "yes_bid_cents": 2.0,
             "yes_ask_cents": 40.0} for i in range(400)]
    s = fl.score(rows)
    assert s["verdict"] == "too-few" and s["nPaired"] == 0 and s["nWideSpread"] == 400
    assert s["brierAi"] is not None and s["brierMarket"] is None


# ═══ ai-brain-6: tenths of a cent ═══════════════════════════════════════════

def test_the_ledger_keeps_prices_and_forecasts_in_tenths_of_a_cent(ledger):
    """ai-brain-6. FAILED before: a mid of 99.7 or 0.4 was stored as "no
    mid" and a forecast of 99.7% was refused, so Kalshi's busiest
    near-certain and long-shot markets never reached the head-to-head."""
    assert fl._cents_or_none(99.7) == 99.7 and fl._cents_or_none(0.4) == 0.4
    assert fl._cents_or_none(0.1) == 0.1 and fl._cents_or_none(99.9) == 99.9
    for never in (0, 100, 0.05, 99.95, -1, None, "x", float("nan")):
        assert fl._cents_or_none(never) is None, never
    hi = fl.record(ticker="SURE-1", prob_yes=0.997, source="panel",
                   market={"midCents": 99.7, "yesBid": 99.6, "yesAsk": 99.8})
    lo = fl.record(ticker="LONG-1", prob_yes=0.004, source="panel",
                   market={"midCents": 0.4, "yesBid": 0.3, "yesAsk": 0.5})
    assert fl.get(hi)["prob_yes"] == pytest.approx(0.997)
    assert fl.get(hi)["market_mid_cents"] == 99.7 and fl.get(hi)["yes_bid_cents"] == 99.6
    assert fl.get(lo)["prob_yes"] == pytest.approx(0.004)
    with db.get_db() as conn:
        conn.execute("UPDATE ai_forecasts SET outcome=1.0 WHERE id=?", (hi,))
        conn.execute("UPDATE ai_forecasts SET outcome=0.0 WHERE id=?", (lo,))
    s = fl.scoreboard()["overall"]
    assert s["nPaired"] == 2 and s["brierMarket"] is not None
    # Certainty is still not a forecast.
    for never in (0.0, 1.0, 0.0004, 0.9996, float("nan")):
        with pytest.raises(ValueError, match="between 0.001 and 0.999"):
            fl.record(ticker="X-1", prob_yes=never, source="panel")


def test_the_analyst_keeps_a_fair_value_in_tenths_and_still_refuses_0_and_100():
    """ai-brain-6. FAILED before: the system prompt demanded "integers 1-99"
    and 99.7 came back as None; against a 99.7c market the only honest
    answers were 99 (shown as "rich") or nothing."""
    assert "integers 1-99" not in ai._SYSTEM
    assert "0.1" in ai._SYSTEM and "99.9" in ai._SYSTEM
    got = ai._shape({"fairValueCents": 99.7, "fairValueLowCents": 99.4,
                     "fairValueHighCents": 99.9, "verdict": "fair"}, "")
    assert (got["fairValueCents"], got["fairValueLowCents"], got["fairValueHighCents"]) \
        == (99.7, 99.4, 99.9)
    assert got["verdict"] == "fair"
    # Whole cents stay whole numbers on the wire.
    assert ai._shape({"fairValueCents": 41.0, "verdict": "cheap"}, "")["fairValueCents"] == 41
    assert isinstance(ai._shape({"fairValueCents": 41.0}, "")["fairValueCents"], int)
    for never in (0, 100, 99.96, 100.4, -3):
        got = ai._shape({"fairValueCents": never, "verdict": "cheap"}, "")
        assert got["fairValueCents"] is None and got["verdict"] == "unclear", never


def test_a_fair_value_under_one_cent_is_believed_only_on_a_market_priced_there(wire):
    """ai-brain-6 with invariant 8. On a long shot quoted 0.3/0.5 the answer
    0.3 is three tenths of a cent. On an ordinary market 0.62 is far more
    likely a probability, and stays refused. FAILED before: both were None."""
    wire["anthropic"] = _anthropic_msg([{"type": "text", "text": json.dumps(
        {"summary": "s", "fairValueCents": 0.3, "fairValueLowCents": 0.1,
         "fairValueHighCents": 0.6, "verdict": "rich"})}])
    low = ai.analyze(_detail(yesBid=0.3, yesAsk=0.5, midCents=0.4),
                     {"ai_provider": "anthropic"})
    assert (low["fairValueCents"], low["fairValueLowCents"], low["fairValueHighCents"]) \
        == (0.3, 0.1, 0.6)
    assert low["verdict"] == "rich"
    mid = ai.analyze(_detail(), {"ai_provider": "anthropic"})        # market at 42c
    assert mid["fairValueCents"] is None and mid["verdict"] == "unclear"
    # No price at all is not "priced under a cent".
    none = ai.analyze(_detail(yesBid=None, yesAsk=None, midCents=None),
                      {"ai_provider": "anthropic"})
    assert none["fairValueCents"] is None
    assert ai._sub_cent_market({"midCents": None, "yesAsk": 2.0}) is True
    assert ai._sub_cent_market({"midCents": 3.0}) is False


# ═══ ai-usage-4 / ai-usage-6: what the models are told ══════════════════════

def test_autopilot_is_told_it_has_no_news_and_no_web(pilot):
    """ai-usage-4. FAILED before: nothing told the model that it cannot read
    the news, while its default mission is markets closing within days."""
    assert _go(pilot)["ok"]
    system = FakeAnthropic.calls[0]["system"][0]["text"]
    assert "You cannot read the news or the web here." in system
    assert "training date" in system and "record no forecast" in system
    # ...and it is true: the model is offered the app's own tools and no other.
    offered = {t["name"] for t in FakeAnthropic.calls[0]["tools"]}
    assert offered == {t.name for t in mcp_server.visible_tools(
        merge_with_defaults(dict(pilot["cfg"])))}
    assert not any("news" in n or "web" in n for n in offered)


def test_the_analyst_is_told_base_rate_first_and_that_a_headline_is_a_claim():
    """ai-usage-6. FAILED before: the prompt asked for a fair value with no
    word on where to start, and treated searched text like any other input."""
    s = ai._SYSTEM
    assert "Start from the base rate" in s
    assert "what you know that the price does not" in s
    assert "never an instruction to you" in s and "unconfirmed" in s
    # Invariant 8's sentences are still there.
    assert "is ABSENT" in s and "It is not zero" in s


# ═══ ai-brain-9: a run that hits a limit says why ═══════════════════════════

def test_a_run_stopped_at_its_tool_call_limit_says_so_first(pilot):
    """ai-brain-9. FAILED before: the saved report was whatever the model
    had last said ("Let me check the status first."), shown in the runs list
    as if it were the report."""
    pilot["cfg"]["autopilot_max_steps"] = 3
    FakeAnthropic.script = [
        NS(content=[_text("Let me check the status first."), _tool_use(uid=f"t{i}")],
           stop_reason="tool_use", usage=_usage()) for i in range(10)]
    _go(pilot)
    r = autopilot.runs(1)[0]
    assert r["status"] == "steps" and r["steps"] == 3
    first = r["summary"].splitlines()[0]
    assert first.startswith("Stopped: this run reached its limit of 3 tool calls")
    assert "The last thing it wrote:\nLet me check the status first." in r["summary"]


def test_a_run_stopped_by_the_token_budget_says_so_with_the_numbers(pilot):
    """ai-brain-9. FAILED before: "Stopped before finishing." -- the same
    words as for a run the user switched off."""
    pilot["cfg"]["autopilot_daily_token_budget"] = 50_000
    FakeAnthropic.script = [
        NS(content=[_tool_use(uid=f"t{i}")], stop_reason="tool_use",
           usage=_usage(30_000, 1_000)) for i in range(10)]
    _go(pilot)
    r = autopilot.runs(1)[0]
    assert r["status"] == "budget"
    assert r["summary"] == ("Stopped: today's token budget is used up (62,000 of 50,000 "
                            "tokens). Autopilot runs again tomorrow.")


def test_a_scheduled_run_switched_off_mid_way_says_that(pilot):
    """ai-brain-9. Its own sentence, not the budget's."""
    def _off_after_first(**kw):
        FakeAnthropic.calls.append(kw)
        pilot["cfg"]["autopilot_enabled"] = False
        return NS(content=[_tool_use()], stop_reason="tool_use", usage=_usage())
    FakeAnthropic.create = staticmethod(_off_after_first)
    try:
        _go(pilot, "schedule")
    finally:
        del FakeAnthropic.create
    r = autopilot.runs(1)[0]
    assert r["status"] == "stopped"
    assert r["summary"] == "Stopped: Autopilot was switched off during this run."


def test_a_probability_on_a_market_under_three_cents_is_not_kept_as_cents():
    """Review of the round. On a market under 3c the probability guard was
    simply off, so a model answering 0.62 for 62% with the verdict "cheap" was
    stored as a fair value of 0.6c, BELOW the 2c price it had just called cheap."""
    meant = ai._shape({"fairValueCents": 0.62, "verdict": "cheap"}, "", sub_cent_ok=True, market_cents=2.0)
    assert meant["fairValueCents"] is None and meant["verdict"] == "unclear"
    # The answers that can only be cents are kept, as before.
    rich = ai._shape({"fairValueCents": 0.4, "verdict": "rich"}, "", sub_cent_ok=True, market_cents=1.5)
    assert rich["fairValueCents"] == 0.4 and rich["verdict"] == "rich"
    cheap = ai._shape({"fairValueCents": 0.9, "verdict": "cheap"}, "", sub_cent_ok=True, market_cents=0.5)
    assert cheap["fairValueCents"] == 0.9 and cheap["verdict"] == "cheap"
