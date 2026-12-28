"""How many script versions were tested on the same data, and the part of the
data no test has seen.

A script changed until its backtest looks good is fitted to the past: the best
of twenty tries reads "profitable" by luck alone about as often as one honest
try in forty would. A backtest of one run cannot know that, so two things are
kept here.

Tries. Every script test that made trades leaves a row: which version of the
script (its code without comments and layout, with the settings the test ran
on), which stretch of time it was shown a result for, and who ran it. The
count for a result is the number of DIFFERENT versions shown a result on at
least a quarter of that stretch, by anybody and over whatever period they
asked for: an agent that tunes forty versions on 60 days and saves the best
must not hand the user a script whose first test on the page's 30 days says
"one try" (at a half it did: the two stretches share just under half).
`replay.verdict` widens the range for that many tries and a profit that does
not survive it is "could be luck". A script that traded and then raised an
error was shown its trades all the same, and is a try.

Held-back data. A script test runs on the older two thirds of the
quarter-hours in the period asked for; the newest third is left out and a
normal test of that period does not read it. A deliberate check plays the
whole period and shows the result of the newest third alone. That look is a
row too, and so is a normal test of ANOTHER period that covered a quarter of
it or more (a shorter period's older two thirds reach into a longer period's
newest third): a held-back part that five versions were shown is not unseen
any more, and its own verdict counts them the same way.

Nothing here can be reset by an agent, and the page has no button for it.
"""
from __future__ import annotations

import ast
import hashlib
import json
import time
from typing import Any, Optional

import db

HELD_ONE_IN = 3           # the newest third is held back
MIN_SIDE = 30             # quarter-hours each part needs (a range needs 30 events)
QUARTER_SEC = 900.0
OVERLAP = 0.25            # a try counts for a stretch it covered a quarter of, or more
KEEP_DAYS = 120.0         # older rows are about data no test can reach any more
AGENT = "mcp"             # mcp_workbench.AGENT_AUTHOR: "mcp" or "mcp:<agent id>"

# The settings a script test can read. A change to one of them is another test
# of the same code; a change to anything else is not.
_CFG_PREFIXES = ("crypto15m_", "script_")
_CFG_KEYS = ("fixed_trade_usd",)
# ... except these, which no test reads: on/off switches, the recorders and
# feeds, and the app-wide exits a script test overrides (script_backtest.
# _EXIT_CFG). Stop all flips crypto15m_enabled, and the same script tested
# again then read "2 versions tested" with a wider range for nothing. The
# built-in bot's entry settings stay in: they shape ctx fields a script may
# read, so a change there counts, which errs to the careful side.
_CFG_NOT_READ = frozenset({
    "crypto15m_enabled", "crypto15m_live", "crypto15m_directional_enabled", "crypto15m_pairs_enabled",
    "crypto15m_record_signals", "crypto15m_spot_ws", "crypto15m_index_reads", "crypto15m_fast_exits",
    "crypto15m_outside_data", "paper_live_data",
    "crypto15m_runners", "crypto15m_session_take_profit_usd", "script_max_enabled",
    "crypto15m_exit_threshold", "crypto15m_stop_loss_pct", "crypto15m_take_profit_cents",
    "crypto15m_stop_slippage_cents",
})


NOT_COUNTED = ("How many versions of a script were tested on this data could not be read, so this "
               "verdict does not allow for them.")


def version(code: str, cfg: Optional[dict]) -> str:
    """A name for "this script with these settings". Comments, blank lines and
    layout are not part of it: a comment added between two tests is not a new
    idea tried on the data."""
    try:
        body = ast.dump(ast.parse(code or ""), annotate_fields=False)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        body = str(code or "")
    used = {k: v for k, v in (cfg or {}).items()
            if (k.startswith(_CFG_PREFIXES) or k in _CFG_KEYS) and k not in _CFG_NOT_READ}
    text = body + "\n" + json.dumps(used, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


def split(closes: list) -> Optional[float]:
    """The close of the first held-back quarter-hour, or None when there is too
    little to hold any back. `closes`: every quarter-hour of the period, once."""
    closes = sorted(set(closes))
    held = len(closes) // HELD_ONE_IN
    if held < MIN_SIDE or len(closes) - held < MIN_SIDE:
        return None
    return float(closes[-held])


def note(kind: str, ver: str, who: str, part: str, frm: float, to: float,
         source: Optional[str] = None, now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    with db.get_db() as conn:
        conn.execute("DELETE FROM backtest_tries WHERE at < ?", (now - KEEP_DAYS * 86400.0,))
        conn.execute(
            "INSERT INTO backtest_tries (at, who, kind, version, part, from_ts, to_ts, source) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (now, str(who or "you")[:80], kind, ver, part, float(frm), float(to), source))


def seen(ver: str) -> bool:
    """Whether a test of this version that made a trade (or a held-back
    check) is on record. A test with no trade leaves no row."""
    with db.get_db() as conn:
        return conn.execute("SELECT 1 FROM backtest_tries WHERE version = ? LIMIT 1",
                            (ver,)).fetchone() is not None


def count(kind: str, frm: float, to: float, part: Optional[str] = None) -> dict:
    """Different versions shown a result on at least a quarter of [frm, to]:
    {total, byAgents}. `part`: only rows of that kind ("held", "work")."""
    span = max(1.0, float(to) - float(frm))
    where, args = "", [float(to), float(frm), OVERLAP * span, kind]
    if part:
        where = " AND part = ?"
        args.append(part)
    with db.get_db() as conn:
        rows = conn.execute(
            "SELECT version, MAX(who LIKE ?) AS agent FROM ("
            " SELECT version, who FROM backtest_tries"
            " WHERE MIN(to_ts, ?) - MAX(from_ts, ?) >= ? AND kind = ?" + where +
            ") GROUP BY version", (AGENT + "%", *args)).fetchall()
    return {"total": len(rows), "byAgents": sum(1 for r in rows if r["agent"])}


def _judge(res: dict, kind: str, ver: str, who: str, unit: str) -> None:
    """Record what `res` showed and put the count on it and in its verdict."""
    import replay
    tested = res.get("tested") or {}
    frm, to = tested.get("fromTs"), tested.get("toTs")
    if frm is None or to is None:
        return
    held = tested.get("part") == "held"
    # A version that made no trade can never be the lucky one, so it is not a
    # try. A look at the held-back part is a look, with trades or without.
    # A script that raised after trading was shown those trades: it counts
    # (uncounted, an error on the last call was a free look at the held part).
    if int(res.get("n") or 0) > 0 or held:
        note(kind, ver, who, "held" if held else "work", frm, to, res.get("source"))
    res["tries"] = count(kind, frm, to)
    if int(res.get("n") or 0) > 0:
        # The verdict is a pure reading of the result: made again, now that it
        # knows how many versions were tried.
        replay.judged(res, unit)


def apply(res: Any, *, code: str, cfg: Optional[dict], who: str = "you",
          since_days: int = 60, now: Optional[float] = None) -> Any:
    """A finished script test with its tries counted and its verdicts made in
    their knowledge. Never raises: a test whose count failed is still a test."""
    if not isinstance(res, dict):
        return res
    try:
        ver = version(code, cfg)
        _judge(res, "script15m", ver, who, "quarter-hour")
        hb = res.get("heldBack")
        if isinstance(hb, dict) and hb.get("fromTs") is not None:
            # How many versions were shown a result on this held-back part: a
            # check of it, or a normal test of another period that reached into it.
            hb["looks"] = count("script15m", hb["fromTs"], hb["toTs"])["total"]
        sig = res.get("signalResult")
        if isinstance(sig, dict) and int(sig.get("n") or 0) > 0:
            # Signals have no quarter-hours to hold back; the period asked for
            # is the stretch.
            now = time.time() if now is None else now
            sig["tested"] = {"part": "all", "fromTs": now - float(since_days) * 86400.0, "toTs": now}
            _judge(sig, "signals", ver, who, "event")
    except Exception:
        import logging
        logging.getLogger(__name__).exception("backtest_tries: count failed")
        # Said on the result: without the count a verdict that the tries would
        # have turned into "could be luck" reads "profitable" and nobody knows.
        try:
            res["tries"] = None
            res["caveats"] = list(res.get("caveats") or []) + [NOT_COUNTED]
        except Exception:
            pass
    return res
