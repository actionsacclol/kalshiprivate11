# Krypt Trader

Electron + React desktop app for trading Kalshi prediction markets. A Python
backend does all market work; the renderer never talks to a network directly.
MIT, local-first, currently **v6.0.0 (beta)**.

## Architecture — three processes, one direction

```
React renderer (src/)            no network, no fs, no secrets
      │  window.krypt.*  (contextBridge, electron/preload.ts)
Electron main (electron/)        owns settings, credentials paths, tray
      │  newline-delimited JSON-RPC over the child's stdin/stdout
Python backend (python/)         Kalshi REST + WS, SQLite, scanners, trader
```

* `electron/system/python-backend.ts` spawns and supervises the backend
  (rapid-restart backoff, plus a 60s ping watchdog that force-restarts a
  *wedged-but-alive* backend — an exit handler alone can't see that).
* `python/service.py` is the RPC entry: `_HANDLERS` dict → `_dispatch_request`,
  fed by `_stdin_reader`. Add a backend feature by adding a handler there.
* `electron/ipc.ts` is the only place renderer input crosses into the backend.
  Input scrubbing lives in `electron/system/sanitize.ts` — kept separate
  *because* `ipc.ts` imports `electron` and so can't be unit-tested.

**Contracts:** `shared/types.ts` = the ENGINE (bot positions, signals, config).
`shared/market.ts` = the TERMINAL (any market the user names). They're
deliberately separate; don't merge them.

## Two halves of the app

* **The bot** — scanners (`scanner.py`), the auto-trader (`trader.py`),
  15-min crypto (`crypto15m*.py`), perps, and the user scripting platform
  (`script_sandbox.py` / `script_engine.py`). Answers *"should I act on this
  one thing I'm watching?"*
* **The terminal** (`python/terminal.py`, ~3.6k lines) — manual trading over
  *any* Kalshi market. Answers *"what's going on and what should I do?"*

## Invariants — these are load-bearing, not style

1. **A value nobody could produce is `null`/`None`.** Never coerced to 0 or a
   default. Kalshi REST is full of zeros meaning "absent": `yes_bid: 0` = no
   bid (prices live in 1..99), `last_price: 0` = never traded. Coerced, each is
   a confident lie a user would trade on. Renders as an em dash.
2. **Per-field provenance.** Terminal rows carry which source produced which
   number (own websocket / fresh REST / cached).
3. **No URLs or hosts from callers.** The renderer names an *entity* (ticker),
   a *column*, an *interval*; the backend picks from hardcoded hosts. That's
   the structural SSRF fix — a URL validator in the middle is the fragile one.
4. **No telemetry.** The app has no backend of its own and reports nothing
   home. `python/tests/test_terminal_privacy.py` *enforces* this — it fails if
   `leaderboard.py` returns, if any module mentions "leaderboard", or if a
   hardcoded Discord webhook URL appears. (The old anonymous-P&L leaderboard
   was removed in the v6 privacy work.) Discord Rich Presence is the one
   deliberate exception, and it's a local pipe carrying no account data.
5. **Secrets never reach a log.** `python/logscrub.py` redacts both by literal
   value and by shape (Discord/Telegram token patterns, PEM blocks, bearer
   headers). Bare UUIDs are deliberately *not* scrubbed — Kalshi order ids are
   UUIDs and are the most useful thing in a trading log.
6. **Cross-venue pairing refuses to be confidently wrong.** `crossvenue.py`
   matches Kalshi↔Polymarket by IDF-weighted rarity with proper nouns as
   identity, because plain token overlap paired "Barack Obama" with "Michelle
   Obama". A mispair renders as a large inviting spread between two different
   questions. Polymarket is **read-only** (`polymarket_public.py`) and a price
   difference is never called an arbitrage — the venues can settle differently.
7. **Remote control adds rails, never removes them.** `remote.py` (+ Discord /
   Telegram transports): bound to one paired user id, DMs only, trading is a
   separate permission that's off by default, and every order is quoted then
   needs a confirmation code. Orders still go through `terminal.preview` /
   `terminal.submit`, so all desktop caps apply.

## Commands

```bash
npm run dev          # vite + electron (predev sets up the Python venv)
npm run typecheck    # tsc on both tsconfig.node.json and tsconfig.json
npm test             # vitest (test/) — 31 tests
npm run py:test      # pytest (python/tests/) — 767 tests
npm run test:all     # typecheck + vitest + pytest
npm run dist         # vite build + PyInstaller + electron-builder
```

`python/live_*_check.py` are **manual** live-network harnesses (terminal,
remote, crossvenue, rules, sharding, staleness). They are not part of pytest
and hit real APIs — run them deliberately, not in CI.

## Packaging gotchas

* `scripts/build-python.mjs` is the real PyInstaller invocation.
  `python/krypt-trader-backend.spec` is a **gitignored generated artifact** —
  editing it does nothing. Add new backend modules as `--hidden-import` in the
  `.mjs`.
* Pin any module that's lazy-imported inside a function, even though
  PyInstaller's static analysis finds it today — a later refactor to a truly
  dynamic import would drop it from the bundle with no build error. This
  matters most for `logscrub`, whose three import sites in `service.py` sit in
  `try/except` blocks that silently fall back to **no redaction**.
* `build/icon.png` and `build/installer.nsh` are referenced by `package.json`
  (linux/mac icon, NSIS include). `installer.nsh` adds and later removes a
  Windows Defender exclusion for the install dir, and deliberately does *not*
  delete user data on uninstall.
* `--add-data` separator is OS-specific (`;` on Windows, `:` elsewhere).

## Conventions

* **Line endings: LF in the repo, mixed on disk.** `.gitattributes` sets
  `* text=auto eol=lf`, so git normalizes on commit — the "CRLF will be
  replaced by LF" warnings are expected, not a problem. But the working tree is
  mixed: most source files (`.py`, `.ts`, `.tsx`, `.mjs`) sit as CRLF while the
  markdown docs are LF. A scripted edit must **detect** the file's existing
  newline and reuse it — read with `io.open(p, encoding='utf-8', newline='')`,
  check for `
`, and build replacements with that. Assuming either one
  turns a one-line change into a whole-file diff, and a literal `"...
"`
  needle simply won't match a CRLF file.
* Comments here explain *why*, usually citing the bug that motivated the rule.
  Match that register — this codebase documents failure modes, not mechanics.
* User state lives in `%APPDATA%/Krypt Trader/`; dev runs fall back to
  `./credentials`, `./python/data`, `./python/logs` when
  `KRYPT_TRADER_USERDATA` is unset. All gitignored — never commit them.
* Safe-by-default: ships on Kalshi **demo** with auto-trading off; crypto15m
  and Scripts each have their own separate live switch, also off.
