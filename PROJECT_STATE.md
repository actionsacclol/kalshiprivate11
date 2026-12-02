# Krypt Trader — State of the Program

**Version:** 6.4.0 (beta), release prepared 2026-10-07 · **Branch:** `v6-ai-agents`
(to be merged into `main` and tagged `v6.4.0`) · **Measurements:** the counts in §1,
§8 and §10 are from the 2026-08-26 snapshot and have not been re-measured since
**License:** MIT · **Platform:** Windows primary; Linux/macOS built but less tested

This is the single place that describes what exists, how it is put together, how
we work on it, what is good, what is not, and what still needs doing. It is
written from the code as it stands on disk today — every count and test result
below was measured, not remembered.

---

## 1. Verified state, right now

| Check | Command | Result |
|---|---|---|
| TypeScript | `npm run typecheck` | **clean** (both `tsconfig.node.json` and `tsconfig.json`) |
| Renderer/Electron unit tests | `npm test` (vitest) | **31 passed**, 2 files |
| Backend tests | `npm run py:test` (pytest) | **852 passed**, 46 files, ~22s |
| Everything | `npm run test:all` | green |
| Packaged installer | `npm run dist` | `release/Krypt Trader-Setup-6.4.0.exe` (CI builds it on the `v6.4.0` tag) |
| `TODO`/`FIXME` markers in first-party source | grep | **0** |

Scale of the thing:

| Area | Size |
|---|---|
| Python backend | 47 modules, ~31.5k lines |
| Python tests | 46 files, ~13.9k lines |
| Renderer + Electron + shared | ~21.4k lines |
| React pages | 22 |
| React components | 28 (12 of them terminal-specific) |
| Electron IPC channels | 100 |
| Backend RPC handlers | 65 |
| Config knobs (`DEFAULT_CONFIG`) | 474 |
| SQLite tables | 18 |
| Catalogued outbound hosts | 18 |

> **Where the code lives.** Everything since v5.0.0 is committed on the branch
> `v6-ai-agents`: the v6.0.0 snapshot (`d01209a`: terminal, remote control,
> privacy rework, AI analysis, MCP agents), then AI agents as the front door,
> the HTTP API, the extra AI providers, the Agent Hub, named agents, and the
> Paper | Live account mode that replaced Kalshi demo. v6.0.0 was never tagged
> or released; **v6.4.0** is the first v6 release. `main` still ends at
> `8c1c4e0 v5.0.0` (the newest tag is `v5.0.0`) until `v6-ai-agents` is merged
> into it and tagged `v6.4.0`. See §9.

---

## 2. Architecture — three processes, one direction

```
React renderer (src/)            no network, no fs, no secrets
      │  window.krypt.*  (contextBridge, electron/preload.ts)
Electron main (electron/)        owns settings, credential paths, tray, referrals
      │  newline-delimited JSON-RPC over the child's stdin/stdout
Python backend (python/)         Kalshi REST + WS, SQLite, scanners, trader, terminal
```

Data flows **down** through that stack and events flow back **up**. The renderer
never opens a socket, never reads a file, never sees a secret.

**Key files:**

- `electron/system/python-backend.ts` (506 lines) — spawns and supervises the
  backend. Rapid-restart backoff *plus* a 60s ping watchdog that force-restarts a
  **wedged-but-alive** backend. An exit handler alone cannot see that state,
  which is why both exist.
- `python/service.py` (2,985 lines) — the RPC entry point. `_stdin_reader` →
  `_dispatch_request` → the `_HANDLERS` dict (65 methods). Tasks are held in a
  strong-reference set because a bare `create_task` can be GC'd while pending —
  a documented asyncio footgun; the renderer just saw an opaque 30s timeout.
- `electron/ipc.ts` (1,243 lines) — the **only** place renderer input crosses
  into the backend. Input scrubbing deliberately lives in
  `electron/system/sanitize.ts` because `ipc.ts` imports `electron` and therefore
  cannot be loaded by a unit test.
- `shared/types.ts` (1,055 lines) — the **engine** contract (bot positions,
  signals, config). `shared/market.ts` (802 lines) — the **terminal** contract
  (any market the user names). Deliberately separate; merging them would produce
  one type with two half-populated halves.

### Adding a feature

1. Backend logic goes in a `python/` module; expose it as a handler in
   `service.py`'s `_HANDLERS`.
2. Add the channel to `electron/ipc.ts`, with any scrubbing in `sanitize.ts`.
3. Expose it on the `window.krypt.*` bridge in `electron/preload.ts`.
4. Type the payload in `shared/types.ts` (engine) or `shared/market.ts` (terminal).
5. Pin any new backend module as `--hidden-import` in `scripts/build-python.mjs`.
6. Test: pytest for logic, vitest for renderer helpers, a `live_*_check.py`
   harness if it touches a real provider.

---

## 3. The two halves of the app

### 3a. The bot — *"should I act on this one thing I'm watching?"*

| Feature | Module(s) | What it does |
|---|---|---|
| **Whale tracker** | `scanner.py` | Watches the live Kalshi trade feed for big taker orders, surfaces the highest-edge ones in real time. |
| **Momentum scanner** | `scanner.py`, `categorize.py` | Volume spikes, price moves, trade clusters; contrarian mode fades the crowd (`contrarian_only` is **on** by default). |
| **Auto-trader** | `trader.py` (2,370 lines) | Sizes by edge, places limit-cross orders, tracks fills/resolutions, reconciles its book against Kalshi on every restart. |
| **15-minute crypto** | `crypto15m.py`, `crypto15m_trader.py` (2,722 lines), `crypto15m_record.py`, `crypto15m_backfill.py` | Kalshi's 15-min BTC/ETH/SOL etc. markets, configurable momentum + model strategy, paper or live executor, multi-runner support. |
| **Perpetuals farmer** | `perps_farmer.py`, `kalshi_perps_api.py`, `perps_ws.py` | Maker-only two-sided volume farming for Kalshi's perps rewards. **A volume engine with a loss budget, not a profit strategy** — auto-halts for the UTC day when measured cost per $ of volume exceeds the bonus rate. |
| **User scripting** | `script_sandbox.py`, `script_engine.py`, `script_backtest.py`, `script_docs.py` | Write Python strategies in-app (CodeMirror editor). AST-validated sandbox by default; money rails (entry-price cap, size caps, per-script daily loss stop). Optional trusted mode = full un-sandboxed Python. |
| **Backtesting** | `backtest.py`, `replay.py`, `turbine_backtest.py`, `coin_optimizer.py`, `strategy_generator.py` | Fee-aware backtest on *your own* resolved signals; tick replay; CaptureTrail trailing-exit simulation; per-coin parameter optimisation. |
| **Indicators / feeds** | `indicators.py`, `spot_ws.py`, `cf_ws.py`, `kalshi_ws.py` | MACD/RSI on 1-min closes; Coinbase WS spot (BRTI-constituent proxy); CryptoCompare; Kalshi market WS. |

### 3b. The terminal — *"what's going on and what should I do?"*

`python/terminal.py` (4,056 lines) is the largest module in the codebase.

- **Discover** — trending (ranked off the live tape, not a 24h counter still
  showing yesterday's finished events), closing soon, newest, most traded,
  watchlist.
- **Market page** — live order book, trade tape, probability chart,
  microstructure panel, calibration panel, resolution-risk notes, your position,
  trade ticket.
- **Per-field provenance** — every number carries whether it came from our own
  websocket, a REST read this second, or a cached one.
- **Standing rules** — stop loss / take profit / price alert attached to a
  position. Thresholds in **probability points** (on a market that already *is* a
  probability, "get me out below 30¢" is the sentence a trader means). A stop
  watches the best **bid** on the side you hold, not the mid — a mid is a price
  at which nobody has offered to buy anything.
- **Cross-venue** (`crossvenue.py`, `polymarket_public.py`) — the same question
  priced on Polymarket, read-only, IDF-weighted matching with proper nouns as
  identity. Never called an arbitrage.
- **Shard balances** — Kalshi allocates collateral per exchange shard and does
  not rebalance for retail accounts, so "I have $2,000" is not one number. The
  split is permanently on screen, and funds can be moved between any two
  exchanges from that bar.
- **Remote control** (`remote.py`, `remote_discord.py`, `remote_telegram.py`) —
  status/balance/positions/orders/rules/history, or quote-and-place a trade, from
  a Discord or Telegram bot you own.

### 3c. Screens (22 pages)

**Terminal group:** Terminal · My Book · Remote
**Engine group:** Dashboard · Strategies · Positions · Signals · 15m Crypto ·
Perpetuals · Scripts · Backtest · History · Profiles
**System group:** Settings · API Keys · Logs · Privacy · Guide · About
**Plus:** Onboarding, TerminalMarket (market detail), Visualizer.

---

## 4. Invariants — load-bearing, not style

These are the rules the codebase is *built around*. Breaking one is a bug even if
nothing crashes.

1. **A value nobody could produce is `null`/`None`.** Never coerced to 0 or a
   default. Kalshi REST is full of zeros meaning "absent": `yes_bid: 0` = an
   empty book side (real prices live in 1..99), `last_price: 0` = never traded.
   Coerced, each is a confident lie a user would trade on. Renders as an em dash.
   *This extends to derived figures* — the Privacy panel reports `calls: null`
   for hosts nobody counts rather than a confident `0`.
2. **Per-field provenance.** Terminal rows carry which source produced which
   number. A price without an attribution is asking for trust the app is trying
   not to require.
3. **No URLs or hosts from callers.** The renderer names an *entity* (ticker), a
   *column*, an *interval*; the backend picks from hardcoded hosts. That is the
   structural SSRF fix — a URL validator in the middle is the fragile version.
4. **No telemetry.** The app has no backend of its own and reports nothing home.
   `python/tests/test_terminal_privacy.py` (308 lines) *enforces* it: the build
   fails if `leaderboard.py` returns, if any backend module so much as mentions
   "leaderboard", or if a hardcoded Discord webhook URL appears. Discord Rich
   Presence is the one deliberate exception — a local pipe carrying no account
   data.
5. **Secrets never reach a log.** `logscrub.py` redacts by literal value (the
   secrets currently loaded, wherever they appear) *and* by shape
   (Discord/Telegram token patterns, PEM blocks, bearer headers). Bare UUIDs are
   deliberately **not** scrubbed — Kalshi order ids are UUIDs and the single most
   useful thing in a trading log.
6. **Cross-venue pairing refuses to be confidently wrong.** IDF-weighted rarity,
   proper nouns as identity, and direction words (`above`/`below`/`over`/`under`)
   removed from the stopword list because a threshold and its exact complement
   scored 1.000. Polymarket is read-only; a price gap is never an "arb".
7. **Remote control adds rails, never removes them.** Bound to one paired user
   id, DMs only, trading is a separate permission that is off by default, every
   order quoted then confirmed with a code. Orders still route through
   `terminal.preview` / `terminal.submit`, so all desktop caps apply.

---

## 5. Safety model

**Defaults ship cold.** **Paper** account mode (Kalshi's real prices,
imaginary money, no Kalshi account needed), auto-trading **off**; `crypto15m`
and Scripts each have their own separate live switch, also off. Paper is the
master: in Paper nothing anywhere can send a real order. Real money needs a
Kalshi key, the Go live checklist, and the engine's own switch.

**Money rails** (all enforced in the backend, not the renderer — the renderer
confirms, the backend refuses):

- Master kill-switch; daily stop-loss (flat dollars **and** a fraction of
  day-start equity — whichever is tighter binds, so one default protects both a
  $100 and a $5,000 account); take-profit; trading-hours windows.
- `max_total_exposure_fraction` 0.35, not 0.75 — committing three-quarters of a
  bankroll by default made the engine a full-account drawdown machine for small
  accounts.
- Per-order contract cap **and** notional cap. Both must be able to bind: the
  contract cap catches a fat-fingered count (10000 for 100), the notional cap
  catches a big number on an expensive market.
- `max_resolution_days` 30 — with 0, a default user's 25 open slots silently fill
  with multi-month politics markets and the bot "stops trading" with capital
  frozen.
- Fee-aware edge gating on by default (near 50¢ the Kalshi taker fee alone is
  ~1.75¢, so a "5pt" gross edge is really ~3.3).
- Shard transfers opt **out** of `_signed_request`'s retry loop — the transfer
  body carries no idempotency key, so a retry after a lost response moves the
  money twice. Pinned by `test_release_blockers.py::test_b10_*`.

**Credentials:** encrypted at rest with Windows DPAPI, tied to the user account,
written atomically at mode 0600, with a marker (`#KRYPT-DPAPI-v1`) and a binary
write mode — text mode would rewrite `\n` → `\r\n` and corrupt both the marker
and the RSA PEM. Never sent anywhere but Kalshi.

**Outbound hosts (14, all catalogued and shown in-app on the Privacy screen):**
`api.elections.kalshi.com`, `external-api-ws.kalshi.com`,
`external-api-margin-ws.kalshi.com`, `external-api.kalshi.com`,
`advanced-trade-ws.coinbase.com`,
`api.coinbase.com`, `api.hyperliquid.xyz`, `min-api.cryptocompare.com`,
`api.coingecko.com`, `discord.com`, `gateway.discord.gg`, `api.telegram.org`,
`gamma-api.polymarket.com`, `clob.polymarket.com`. The panel also reports
**unlisted** hosts that were measured but not catalogued — if that list is ever
non-empty, the catalogue is stale and the panel says so rather than
under-reporting.

**Stated honestly rather than glossed:**

- The script sandbox is a guardrail against accidental damage and naive-malicious
  scripts, **not a hard security boundary**. CPython sandboxes are escapable by a
  determined attacker. Trusted mode runs with the same privileges as the trading
  engine, in the process holding the decrypted API key. The UI says exactly that
  before letting a user flip a script to trusted.
- Remote control sends your positions, balance and orders through Discord's or
  Telegram's servers in plaintext-to-them. Inherent to using a chat app as a
  terminal; named in the Privacy panel; off until switched on.
- The bundled strategies are heuristics with **no proven, fee-adjusted edge**.

---

## 6. How we work

### Commands

```bash
npm run dev          # vite + electron (predev creates python/.venv, ~30s first run)
npm run typecheck    # tsc on tsconfig.node.json AND tsconfig.json
npm test             # vitest (test/) — 31 tests
npm run py:test      # pytest (python/tests/) — 852 tests
npm run test:all     # typecheck + vitest + pytest      <-- the gate before any commit
npm run dist         # vite build + PyInstaller + electron-builder -> release/
npm run py:backtest  # fee-aware backtest on your own resolved signals
npm run py:backtest15m
npm run py:backfill  # historical 15m candles
npm run py:turbine   # turbine strategy library
npm run gen:referrals
```

### Live-network harnesses — run by hand, never in CI

`python/live_terminal_check.py`, `live_remote_check.py`,
`live_crossvenue_check.py`, `live_rules_check.py`, `live_sharding_check.py`,
`live_staleness.py`.

They hit real APIs. Unit tests pin *our* logic; these pin *Kalshi's* — a renamed
field, a tier that 400s, a candle endpoint that needs both timestamps. Every
provider in `terminal.py` gets a line in `live_terminal_check.py` the same day it
is written. Signed endpoints are skipped unless credentials for the active
environment are already saved, and no harness ever places an order.

```bash
python/.venv/Scripts/python.exe python/live_terminal_check.py
```

### Line endings — the one convention that bites scripted edits

`.gitattributes` sets `* text=auto eol=lf`, so git normalises on commit and the
"CRLF will be replaced by LF" warnings are **expected, not a problem**. But the
working tree is mixed: source files (`.py`, `.ts`, `.tsx`, `.mjs`) sit as CRLF
while the markdown docs are LF. A scripted edit must **detect** the file's
existing newline and reuse it — read with
`io.open(p, encoding='utf-8', newline='')`, check for `\r\n`, and build
replacements with that. Assuming either one turns a one-line change into a
whole-file diff, and a literal `"...\n"` needle simply will not match a CRLF
file.

### Packaging

- `scripts/build-python.mjs` is the real PyInstaller invocation.
  `python/krypt-trader-backend.spec` is a **gitignored generated artifact** —
  editing it does nothing.
- Add every new backend module as `--hidden-import` there. Pin modules that are
  lazy-imported inside a function even though static analysis finds them today —
  a later refactor to a truly dynamic import would drop them from the bundle with
  **no build error**. This matters most for `logscrub`, whose three import sites
  in `service.py` sit in `try/except` blocks that silently fall back to *no
  redaction*.
- `--add-data` separator is OS-specific (`;` on Windows, `:` elsewhere).
- `build/icon.png` and `build/installer.nsh` are referenced from `package.json`.
  `installer.nsh` adds and later removes a Windows Defender exclusion for the
  install dir, and deliberately does **not** delete user data on uninstall.
- Only `python/requirements.txt` (httpx, cryptography, websockets) is bundled.
  `requirements-dev.txt` (pytest) never ships.

### Code register

Comments explain **why**, usually citing the bug that motivated the rule. This
codebase documents failure modes, not mechanics. Match that — a comment that
restates the line below it is noise here.

### User state

`%APPDATA%/Krypt Trader/`. Dev runs fall back to `./credentials`,
`./python/data`, `./python/logs` when `KRYPT_TRADER_USERDATA` is unset. All
gitignored — never commit them.

### Release process

An adversarial multi-agent audit before each release, then fix everything it
finds. v5.0.0 was a 39-agent swarm; v6.0.0 was 61 agents → 47 findings → each
attacked by an independent skeptic → 36 survived → merged to 28 defects, all
fixed. Notably: *in almost every case the correct implementation already existed
elsewhere in the same file* — these were divergences from the codebase's own
pattern, which is the argument for keeping the patterns explicit.

---

## 7. Pros — what is genuinely good here

**The data-honesty discipline is the standout.** Invariant 1 is applied
consistently and to derived values, not just raw ones. Very few trading UIs
distinguish "no bid" from "a bid of zero"; this one does, and enforces it in
tests.

**Failure modes are documented at the site of the fix.** `crossvenue.py`'s
docstring lists the four real false pairs a naive matcher produced.
`perps_farmer.py` states its own economics and the rate at which it becomes
uneconomic. Docstrings cite incident amounts (the −$6.56 incident a
`crypto15m_trader` function records). This is institutional memory that survives
turnover.

**Security posture is structural rather than filtered.** No caller-supplied
hosts, so there is no URL validator to bypass. `sanitize.ts` was extracted
specifically so the code standing between a hostile renderer and a
money-spending backend could be tested at all.

**Privacy is enforced by test, not by promise.** Removing the leaderboard and
then writing a test that fails the build if it returns — including a grep for the
string in any backend module — is the right shape.

**The test suite is large and behavioural.** 852 backend tests pin defects *by
the state they produced*, not by code shape. `test_release_blockers.py` is a
model of this: each test names the money outcome the bug caused.

**Honest self-assessment in user-facing copy.** The README says the strategies
have no proven edge. The sandbox docstring says it is not a security boundary.
The remote docstring names what it cannot protect against. That is rare and worth
protecting.

**Safe defaults are actually safe.** Paper + off + off + off. Nothing trades
real money by accident.

**Zero `TODO`/`FIXME` in first-party source.** Work gets finished or gets a test.

---

## 8. Cons — real weaknesses

**Renderer test coverage is thin to the point of being nominal.** 31 vitest tests
across **2 files** (`sanitize.test.ts`, `usePoll.test.tsx`) against ~21.4k lines
of TypeScript. `Crypto15m.tsx` alone is 1,505 lines with no test. The vitest
config's own comment admits the TS half "had none, and it showed" — that was the
motivation, but coverage never grew past the two files that prompted it.

**CI does not run the renderer tests.** `.github/workflows/ci.yml` runs
`npm run typecheck` and `pytest` only. `npm test` is absent, so a vitest
regression lands on `main` unnoticed. The local gate (`test:all`) is stricter
than the remote one, which is backwards.

**Very large modules.** `terminal.py` 4,056 · `service.py` 2,985 ·
`crypto15m_trader.py` 2,722 · `db.py` 2,629 · `trader.py` 2,370 · `ipc.ts` 1,243 ·
`Crypto15m.tsx` 1,505. Coherent internally, but the review surface for any change
to them is large — and it is exactly where "the correct implementation already
existed elsewhere in the same file" divergences come from.

**474 config knobs.** An enormous surface. Every knob is a state the engine can be
in, and no test suite can cover the product of them. Many are well-defended with
comments explaining why a default is what it is, but a user tuning by feel has a
lot of rope.

**`python/tests/test_service_rpc.py` is a 0-byte file.** The RPC dispatch layer —
65 handlers, the boundary every renderer request crosses — has an empty test file
sitting where its tests should be. Either the intent was recorded and never
executed, or the tests were lost.

**Two `datetime.utcnow()` deprecation warnings** in `db.py` (lines 2144 and
2595). Harmless today; removal is scheduled in a future Python.

**No code signing.** Windows SmartScreen prompts on first launch; Linux/macOS
builds are unsigned and explicitly less tested.

**Single-maintainer bus factor**, on a codebase whose safety properties depend on
conventions that live in `CLAUDE.md` and in docstrings rather than in types.

**`CLAUDE.md` is stale on the test count** — it says 767 pytest tests; the actual
figure is 852. Small, but it is the file that onboards every future contributor
and agent.

**Backtest honesty caveat.** The fee-aware backtest measures net edge on *your
own resolved signals* — a sample selected by the very gates being evaluated. It
is the right tool and the README rightly recommends running it, but it cannot
tell you anything about the trades the gates rejected.

---

## 9. What needs work — prioritised

### P0 — do before anything else

1. **Merge and tag v6.4.0.** The release is committed on `v6-ai-agents`;
   merge it into `main`, tag `v6.4.0` (the installer workflow refuses a tag
   that doesn't match `package.json`), and push. Until then `main` and its
   newest tag still describe v5.0.0.

### P1 — soon

2. **Add `npm test` to CI.** One line in `.github/workflows/ci.yml`. CI should
   run what `test:all` runs; right now it runs a strict subset.
3. **Write `test_service_rpc.py`.** The empty file is a standing marker. At
   minimum: unknown-method handling, malformed JSON lines being skipped without
   killing the reader, handler exceptions producing an error response rather than
   a hang, and the `_bg_tasks` strong-reference behaviour that was added because
   tasks were being garbage-collected mid-flight.
4. **Pin `capturetrail` as a `--hidden-import`.** It is currently reached only
   transitively, through `replay.py`'s top-level import. PyInstaller's static
   analysis finds it today; the project's own rule says pin it anyway, precisely
   because a future refactor to a dynamic import would drop it silently.
   (`bundle_staleness` and the `live_*_check` harnesses are correctly unpinned —
   they are dev tools that should not ship.)
5. **Refresh `CLAUDE.md`** — test count 767 → 852, and confirm the module list
   still matches disk.

### P2 — the real quality gap

6. **Grow renderer test coverage.** Two files is not a suite. Highest-value
   targets, in order: the trade-ticket path in
   `src/components/terminal/TradeTicket.tsx` (it is where a user commits money);
   the em-dash / absent-value rendering helpers in `src/utils/format.ts` and
   `src/components/terminal/atoms.tsx` (invariant 1 lives or dies there and is
   currently only enforced backend-side); then the `Crypto15m.tsx` and
   `Settings.tsx` state logic.
7. **Fix the two `datetime.utcnow()` call sites** in `db.py` — mechanical, and it
   removes noise from every test run.

### P3 — worth doing, no deadline

8. **Consider splitting `terminal.py`.** Natural seams already exist: discovery,
   market/book/tape reads, standing rules, preview/submit, and the host catalogue
   + `network_report`. The last in particular is a privacy concern living inside a
   trading module.
9. **Code signing** for Windows, and a decision on whether Linux/macOS builds are
   supported or best-effort — the README says "less tested", which is honest but
   leaves users guessing.
10. **A knob-audit pass.** With 474 config keys, find the ones no code path reads
    any more. A dead knob has already happened once: the old `sizing_max_edge`
    default of 20 sat above the scorer's cap of 10, so edge-scaled sizing was
    permanently stuck near the minimum. A test asserting every `DEFAULT_CONFIG`
    key is read somewhere would catch the next one.
11. **Date-stamp the perps-rewards assumptions.** `perps_farmer.py` encodes
    observed 2026-07 bonus rates and fee tiers. When Kalshi changes them, the
    auto-halt threshold silently becomes the wrong threshold. A dated constant
    block and a note in the Guide would make that staleness visible.

---

## 10. Quick reference

**Backend modules by size:** `terminal.py` 4056 · `service.py` 2985 ·
`crypto15m_trader.py` 2722 · `db.py` 2629 · `trader.py` 2370 · `kalshi_api.py` 1381 ·
`config.py` 1111 · `script_engine.py` 1047 · `scanner.py` 836 · `crypto15m.py` 820 ·
`kalshi_ws.py` 798 · `perps_farmer.py` 667 · `kalshi_perps_api.py` 663 ·
`script_backtest.py` 616 · `replay.py` 563 · `backtest.py` 538 · `kalshi_auth.py` 520 ·
`perps_ws.py` 513 · `live_staleness.py` 491 · `remote.py` 482 · `crossvenue.py` 474 ·
`script_sandbox.py` 401 · `webhook.py` 387 · `script_docs.py` 358 ·
`polymarket_public.py` 318 · `spot_ws.py` 317 · `remote_discord.py` 288 ·
`indicators.py` 255 · `remote_telegram.py` 238 · `coin_optimizer.py` 193 ·
`turbine_import.py` 188 · `cf_ws.py` 180 · `crypto15m_record.py` 178 ·
`crypto15m_backfill.py` 171 · `capturetrail.py` 145 · `logscrub.py` 137 ·
`categorize.py` 128 · `strategy_generator.py` 122 · `turbine_backtest.py` 119 ·
`bundle_staleness.py` 101 · `rules.py` 72

**SQLite tables (18):** `markets`, `events`, `trades`, `alerts`, `whale_trades`,
`market_snapshots`, `bot_positions`, `order_events`, `daily_stats`,
`pnl_snapshots`, `risk_state`, `crypto15m_positions`, `crypto15m_signals`,
`crypto15m_ticks`, `perp_farm_fills`, `bot_runs`, `terminal_rules`,
`user_scripts`.

**RPC handler groups (65 total):** terminal (16) · remote (5) · crypto15m (4) ·
scripts (9) · trading/engine (11) · credentials (5) · data (6) ·
backtest & research (7) · misc (2).

**Docs in repo:** `README.md` · `CHANGELOG.md` · `CLAUDE.md` (contributor/agent
conventions) · `CONTRIBUTING.md` · `SECURITY.md` · `DISCLAIMER.md` · `LICENSE` ·
this file.
