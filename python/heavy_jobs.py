"""Work heavy enough to need its own process (service._run_heavy).

A backtest reads hundreds of thousands of rows and an export writes hundreds of
megabytes. Inside the trading process that would hold up the stop-loss timer.
A worker process shares nothing with the backend at runtime, so the settings,
the account scope and the database path all arrive in `p`.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

import db

_TABLES = ("crypto15m_signals", "crypto15m_ticks", "crypto15m_positions",
           "whale_trades", "alerts", "scan_coverage")


def _use_db(p: dict) -> None:
    """The price tape, order-speed and poll-clock files all live beside the
    database, so this one path points the worker at all of them."""
    path = Path(p["dbPath"])
    if db.db_path() != path:
        db.db_path = lambda: path


def c15_backtest(p: dict) -> dict:
    _use_db(p)
    import replay
    return replay.replay(p["cfg"], env=p["env"], since_days=p["sinceDays"], source=p.get("source") or "recorded")


def reality_check(p: dict) -> dict:
    _use_db(p)
    import reality_check as rc
    return rc.run(p["cfg"], since_days=p["sinceDays"])


def main_backtest(p: dict) -> dict:
    _use_db(p)
    import replay
    return replay.replay_main(p["cfg"], since_days=p["sinceDays"], bankroll=p.get("bankroll"))


def signals_to_price(p: dict) -> list:
    _use_db(p)
    import replay
    return replay.signals_to_price(p["cfg"], since_days=p["sinceDays"])


def script_backtest(p: dict) -> dict:
    _use_db(p)
    import script_backtest as sb
    return sb.run(p["cfg"], p["code"], trusted=p["trusted"], env=p["env"], since_days=p["sinceDays"],
                  source=p.get("source"), held_back=bool(p.get("heldBack")))


def export_research(p: dict) -> dict:
    """The collected data as CSVs under data/exports/<stamp>/, a row at a time:
    whole tables did not fit in memory for somebody who records around the clock."""
    _use_db(p)
    out = db.db_path().parent / "exports" / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    files = []
    with db.get_db() as conn:
        for table in _TABLES:
            rows = conn.execute(f"SELECT * FROM {table}")
            path = out / f"{table}.csv"
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([c[0] for c in rows.description])
                w.writerows(tuple(r) for r in rows)
            files.append(str(path))
    if p.get("tape"):
        import price_tape
        files += [str(f) for f in price_tape.export_csv(out)]
    return {"dir": str(out), "files": files}
