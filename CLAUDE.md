# Krypt Trader

Electron + React desktop app for trading Kalshi prediction markets. A Python
backend does all market work; the renderer never talks to a network directly.
MIT, local-first, currently **v7.0.0 (beta)**.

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
* **AI analysis** (`python/ai_analyst.py`) sits on the terminal, not the bot.
  The app has no AI account of its own: the user brings a key (Anthropic,
  OpenAI, OpenRouter, Gemini) or a model on their own machine (Ollama, LM
  Studio — no key, no bill). Six providers, deliberately NOT one
  "OpenAI-compatible" shim — they differ in where the system prompt goes, how
  web search is declared (or whether it exists), what a citation looks like and
  which failure means "your key is wrong" vs "start the server", and each has
  to be right for the error to be actionable. Anthropic and OpenAI keep their
  SDK paths; the other four live in `python/ai_providers.py` on plain `httpx`,
  with a per-provider **capability table** (`CAPS`: web search, tool calling,
  token accounting, pricing) and **error table** (`ERRORS`). Only OpenRouter
  and LM Studio share a transport (they really are Chat Completions). Gemini
  uses its native REST API, not Google's OpenAI-compatible endpoint: a bad key
  is HTTP 400 `API_KEY_INVALID` there, and search citations only exist as
  native `groundingMetadata`. Ollama uses native `/api/chat` because only it
  takes `num_ctx` — Ollama silently truncates an overflowing prompt from the
  FRONT, which drops the system prompt, so the window is set and overflow
  refused. What is NOT per provider is parsing: every reply goes through the
  same `_extract_json`/`_shape` (invariant 8), after `<think>` blocks are
  stripped so a reasoning model's draft `{...}` can't win. Hosts are constants
  in `ai_providers` (local ones on `127.0.0.1`, proxies ignored, redirects
  never followed); the renderer names a provider id and a shape-checked model
  id. `ai_analyst.check_provider(provider) -> {ok, message, models?}` is the
  key/connection test and uses free endpoints (model listings) only, never a
  billed completion.
* **AI agents** (`python/mcp_server.py`) — an MCP server the user's own Cursor /
  Claude Code / Claude Desktop / Codex connects to, to read markets, forecast,
  and trade on paper (`paper_book.py`: real books, imaginary money) or live.
  Claude Desktop only speaks stdio through its config file, so it launches the
  backend exe with `--mcp-stdio` (`mcp_bridge.py`, dispatched at the very top of `service.py`
  before logging or engine imports) and it forwards to the running app. Codex
  speaks streamable HTTP natively and connects straight to the listener.
* **Paper | Live** (`config.account_mode`, `python/paper_exchange.py`) — the
  app-wide account mode that replaced Kalshi's demo exchange (retired: its
  books weren't production's and new accounts barely worked). Paper = Kalshi
  PRODUCTION prices, imaginary money, no Kalshi account needed; Live = the
  user's real account. See invariant 11.
* **Forecast scoreboard** (`python/forecast_ledger.py`) — every AI fair value
  (Analyse button and agents) is scored by Brier against the market mid AT THE
  TIME, once the market settles. It answers the only question that matters
  before anyone sizes off a model: does it beat the price? The legs of one
  event count as one event; a mid is a price only when bid and ask are within
  10c (`MAX_SPREAD_CENTS`, else the forecast is scored alone and counted in
  `nWideSpread`); "ai-better" needs 100 events and three standard errors
  (`AHEAD_MIN_SCORED`, `AHEAD_SE`) and the screens still say it could be luck.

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
   The AI provider keys are registered there too (`ai_anthropic_key`,
   `ai_openai_key`, `ai_openrouter_key`, `ai_gemini_key`), with shape rules
   as a second pass (`sk-…`, `AIza…`), and they live in the encrypted
   credential store, never in `settings.json` — profile export and the
   version-change backup both copy that file in the clear. The Gemini key goes
   in the `x-goog-api-key` header, never a URL query string.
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
8. **The AI is an argument, never an order.** `ai_analyst.py` renders absent
   fields to the model as `--`, and the system prompt says in those words that
   `--` is not zero — Kalshi sends `yes_bid: 0` for no-bid, and a model handed
   that zero writes confident analysis of a price that does not exist. Coming
   back, a fair value outside 0.1..99.9 becomes `None` (one decimal, as Kalshi
   quotes; a number under 1 is believed only when the market itself is under
   3c and the verdict does not contradict it) and a verdict with no number
   behind it is forced to `unclear`; that field is the one thing in the panel
   somebody would size a position from. The panel has no trade button and no
   order path, and an analysis runs only on a click — never on a poll, because
   every call is billed to the user. (The in-app panel stays order-less; agent
   trading is a separate, opt-in surface — invariant 9.) The ONE timer-driven
   AI call is Autopilot (`autopilot.py`): off by default, its own confirmed
   switch, and three budgets enforced before each call — runs/day, tokens/day,
   tool calls/run. It is just another MCP client (`mcp_server.call_tool`), so
   it has no order path or permission of its own. It runs on any provider whose
   model can call tools, and refuses one that can't BEFORE a run is recorded
   (`autopilot.tool_refusal`). A turn with no usage block (local servers) is
   counted as an estimate from text length, never as zero, and the run says so.
9. **AI agents add rails, never remove them.** `mcp_server.py` binds 127.0.0.1,
   needs a bearer token from the encrypted store (registered in `logscrub`),
   and refuses a foreign Host or Origin (DNS rebinding). Trade mode is
   off | paper | live — live is its own deliberate switch. **No buy without a
   forecast, no forecast without an edge**: a buy must cite a `record_forecast`
   on that market from the last 30 min and beat the limit by
   `mcp_min_edge_cents` AFTER Kalshi's fee. Agent caps (per order, per day,
   open positions) stack on the terminal caps; live orders go through
   `_h_terminal_submit`, the same wrapper as the desktop ticket. An agent may
   only sell/cancel what it opened — what its buys FILLED, never what they
   asked for, in the account mode the app is in now (every ownership/spend
   query is scoped by `kalshi_env`: 'paper' vs 'production') — and every
   attempt lands in `mcp_orders`. The account mode narrows the trade mode:
   in Paper `trade_mode()` turns a global "live" into "paper". Vet → send → record
   runs under one lock (`_money_lock`), or parallel calls each pass a cap
   that fits one.
   The token never reaches the renderer: `mcp:copyConfig` goes backend → main
   → clipboard.
   **Every caller is one of the user's named agents** (`mcp_agents.py`,
   `mcp_agents` in config, mirrored in `shared/agents.ts`), and its OWN token
   (`mcp_token_<id>`, encrypted, registered in `logscrub`) is the only thing
   that says which — never a client name. Default holds the original
   `mcp_token`, so old configs keep working; a deleted or switched-off
   agent's token is refused. An agent's **rules only narrow**: they are
   checked in `vet()` on every buy (preview, place, approval re-vet), its min
   edge is max(global, agent), its caps min(global, agent), and the global
   caps still bind all agents together under the one `_money_lock`. Its guide
   is text for the model and unlocks nothing. The global trade mode is the
   master (off ⇒ none, paper ⇒ all paper, live ⇒ only agents set to live).
   "Only what it opened", the forecast a buy cites, spend and positions are
   all **per agent** (`agent_id` on `mcp_orders`, `paper_fills`,
   `ai_forecasts`; legacy rows are Default's).
   Beyond trading, `mcp_workbench.py` offers research data, backtests, strategy
   scripts and engine settings — each behind its own user toggle
   (`mcp_allow_*`, all off). Every config key is classified protected / live /
   settings, and `test_every_config_key_is_classified` fails until a new key is
   placed, so a new knob is never silently agent-writable. **No toggle
   crosses:** `kalshi_env`, any `mcp_*` key (an agent that can raise its own
   caps has none), credentials/webhooks/remote/ai keys, the terminal caps, the
   recorders, and trusted scripts — agent scripts are always sandboxed, saved
   disabled, author-tagged per named agent, and it may only edit or switch its own
   (a forecast-only agent writes no scripts or settings at all). Settings
   changes ride `mcp:configPatch` to main (which filters again) exactly like a
   supervisor script's patch. The workbench reaches service handlers only
   through `_MCP_RPC_ALLOWED`.
   The **fewer-turns tools** save calls, never rails: `record_forecasts` runs
   each item through record_forecast's own checks and ledger row;
   `close_position` sizes from the agent's own FILLS and hands the sell to
   `t_place` (vet, approval, audit); `cancel_all_orders` withdraws only the
   caller's pending approvals (under `_money_lock`, so `decide` can't race
   it) and cancels only its own resting orders; `get_cross_venue` is the
   Terminal's `crossVenue` handler (unsure matches stay unpriced);
   `get_price_history` keeps no-trade periods null. The instructions tell an
   agent that Kalshi's own MCP connector (read-only, OAuth) shows the REAL
   account in any mode.
   **Live agent orders wait for approval by default** (`mcp_live_approval`;
   anything but an explicit `False` keeps it on). A queued order counts
   against the daily spend cap while it waits, is RE-VETTED at the moment of
   approval, expires after 10 min (an expired row stops counting against any
   cap even if nobody ever answered it), and can be answered in the app or by
   phone (`approve N`, behind the remote trading switch). A **daily loss
   stop** (realised today + open losses at the bid; unrealised gains never
   offset) halts agent buys for the UTC day; exits are never blocked. A
   position with no bid, or whose read failed, counts at its FULL cost — the
   stop fails closed, never open — and if the live portfolio can't be read at
   all, buys are refused. Rate limits are per agent under a shared ceiling,
   so one looping agent can't starve the others. Another agent's forecast id
   gets exactly the answer a missing one would. A deleted or switched-off
   agent's paper positions leave the shared position cap (the user closes
   them with `mcp_agent_close_paper`, never agent-reachable), and its token
   file is pruned only on a save that carries `pruneAgentTokens` — never on a
   reset or replace.
   `move_funds` moves cash between the user's own Kalshi exchange shards
   (live agents only, through `shard_rail.move`): nothing leaves the account,
   it shares the daily cap with the app's automatic moves — agents together
   get at most half of it and wait 30 s between moves, so a looping agent
   can't starve the app's own rail — and every move is audited in
   `shard_transfers` under the agent's id (a factory reset keeps that table).
   The rail and its cap (`shard_auto_move*`) are protected — no agent can
   loosen them.
   **Withdrawing outlives trading:** in a Live account an agent can still
   list and cancel its OWN resting live orders with the trade mode off (the
   `unwind` tool permission) — after Stop all its real limit order would
   otherwise rest and fill with nobody able to pull it. Nothing else unlocks.
   **Stop all** (`shared/stopAll.ts`, applied by main's `trading:stopAll`,
   which reports an unconfirmed push) also revokes `mcpAllowLiveSwitches`, or
   an agent could switch every engine straight back on.
   The **plain HTTP API** (`/api/v1/tools`, `/tools/{name}`, `/openapi.json`)
   is a second door on the SAME listener — same Host/Origin/token checks — and
   every call goes through `call_tool`, so it has no rail of its own to drift;
   it is off until `mcp_http_enabled`. Callers are labelled `http:<user-agent>`
   (a label, not an identity): "only what it opened" is scoped to the named
   agent its token resolves to (Autopilot passes `autopilot_agent_id`
   in-process), never to the user's book.
   The **Connections** panel (`health.py`, `healthCheck`) runs network checks
   (signed Kalshi read, AI key check, loopback call) only on "Run checks".
   Every tool call emits `mcp:toolCall` from `call_tool` itself (so no
   transport can skip it), built from whitelisted fields only (plus the
   token-resolved agent id and its name, control-stripped and capped) — never raw
   args, which an injected agent could fill with its own token — with every
   surviving string run through `logscrub.looks_secret` (case-folded), and
   token-bucket throttled; `test_agent_stream.py` feeds a token through every
   argument and asserts it never comes out.
10. **The Agent Hub is read-only and never triggers backend work.** The scenes
   (`src/hub/`, lazy three.js) see `useApp()` state only; the stage's backtest
   read is a cached `turbine.library()` — never with `rerun`, and never
   `turbine.optimize`, which is the real Coin Optimizer (the simulation build
   ran it every ~20 s for an animation). No order path, no config writes.
   Rooms are fed by `src/state/activity.ts`, a renderer-memory event bus that
   pages publish to AFTER a real action completes (never telemetry, never
   persisted); the hub only listens to it, to backend pushes already sent
   (`scripts.onLog`, `onMcpOrder`, `onMcpToolCall`, `onRule` via App.tsx), and
   polls just `autopilotStatus` (local, no network). The user's own agents are crew only when a real
   call arrived. A NAMED agent (shared/agents.ts) is keyed by
   the `agentId` its token resolved to and drawn with its config name, emoji
   and colour (`hubAgentIdentity` in `src/utils/agents.ts`); an event without
   one, and the un-renamed Default agent, keep the client/model identity.
   No timer creates work: a room with no event
   idles, and `test/hubActivity.test.ts` pins it. *Walk* (`src/hub/walk.ts`,
   first person in the Spaceship) is a camera and nothing else:
   collision and the EXIT doors are pure geometry from `layout.ts`
   (`test/hubWalk.test.ts`), and it reads no state the scene didn't
   already. The ship's full walls, windows and roof (`engine/walkshell.ts`)
   are a group shown only on foot — the isometric view never draws them. The
   crew you can talk to (`engine/npcs.ts`, E) are characters: no line carries
   a digit (`test/hubNpcs.test.ts`), so none can state a figure. A
   number nobody produced (no saved backtest, a win rate over zero trades) is
   a dash or words, never invented; PAYDAY fires only on real settlements /
   session-P&L steps (`src/hub/payday.ts`).
11. **Paper is the master; nothing in Paper can reach the real account.**
   `account_mode` (paper | live, default paper; a personal key, never in a
   profile; `protected` for agents) sets the ledger scope: `kalshi_auth`'s env
   is `"paper"` or `"production"`, and every env-scoped query (caps, exposure,
   ownership, daily risk, runs) therefore keeps paper and live rows apart.
   Old `'demo'` rows stay as history and count toward nothing. Three layers
   keep Paper from spending: kalshi_api's account functions (orders, fills,
   positions, balance) route to `paper_exchange` — ONE seam for the
   auto-trader, terminal ticket, phone orders and standing rules;
   `_signed_request` (and the perps one) refuses in Paper; and
   `kalshi_auth.sign_headers` raises `PaperModeError` before a key is read —
   so a new engine that forgets to route still cannot sign. Paper dials the
   websocket only with the user's switch **Live Kalshi data in Paper**
   (`paper_live_data`, off, personal, `protected` for agents, exact `true`
   only; `PaperLiveData.tsx` on the 15m page, Settings and API Keys).
   `kalshi_auth.sign_data_feed_handshake()` is the ONE thing Paper signs: it
   takes no method and no path (the string is two constants, GET and the ws
   path), reads the pair straight from disk so the cache `sign_headers` uses
   stays empty, and `kalshi_ws` is its only caller
   (`test_paper_live_data.py` fails on a second caller, on a parameter, and
   on a third reader of `load_env_credentials`). Kalshi's websocket takes
   subscribe / unsubscribe / list / update commands and nothing else (its
   AsyncAPI reference, read 2026-12-27), so nothing can be ordered over it.
   The connection is `data_only`: it subscribes `trade`, `ticker`,
   `orderbook_delta`, lifecycle and the index, never `fill` or
   `market_positions`, and a private message that arrives anyway is dropped
   (also the last fill of a Live connection closing on a switch to Paper).
   Switching it off or removing the key closes it within a pass
   (`_Client.set_env`), and a connection that is closing serves nothing from
   the moment its loop ends: the close handshake took the whole 5 s on the
   busy stream and the frozen books were served as live meanwhile (measured
   2026-12-27, also true of every forced reconnect in Live). The feed is
   about 0.3 GB an hour on the wire (Kalshi agrees to permessage-deflate;
   1.8 to 3.3 GB decoded, nine tenths of it order book changes), which the
   panel says. Every consumer already keys on what the feed holds
   (`ticker_quote`, `orderbook`, `cf_ws.fresh_spots`), so with it on Paper
   prices on the index itself (`spotSource` `kalshi-cf`, no public index
   reads), reads its books and fast exits from the feed, and records the
   live book. The perps feed stays Live only. Otherwise market data is
   public REST. The
   15m engine and scripts keep their own paper simulation, FORCED in Paper
   (`force_paper` / `kalshi_auth.is_paper()`), and MCP agents narrow to
   paper; every engine's own live switch only narrows Live, never widens
   Paper. One paper bankroll (`paper_bankroll_usd`): `paper_book` is the one
   ledger (account fills under owner `'account'` — reserved, never an agent
   id), and `book_cash` folds in the 15m/script paper rows. A resting paper
   order fills only when the real book later CROSSES its limit, at its limit,
   and never twice from the same visible depth (`seen_cross_qty`, shared
   across resting orders on the same level). An unreadable book is `None`
   (`kalshi_api.read_orderbook`), never an empty book — an empty one would
   reset the seen depth and refill the same offer after a network blip. Fills
   are booked one row per price level, so ledger cost matches paper cash. The key
   test (`verify_saved_key`) signs one read with the saved pair WITHOUT
   flipping the global env, so it works in Paper. A decision is carried out
   in the scope it was made in: entries, exits, rules, ticket sends and phone
   confirms pass `pin_env` / `scope` — so do agent sends and approvals
   (`HOOKS.submit(scope=...)`), manual ledger writes, and every engine
   cancel/re-read after an await — and a Paper<->Live switch in between
   is refused BEFORE routing or signing (409 `scope_changed`, not delivered
   — never `env_changed`, which callers treat as maybe-delivered). Back to
   Paper is confirmed in-app because Paper also pauses the exits managing
   real positions. The paper starting balance in effect is fixed in
   `paper_state` and changes only at Reset, so editing it is never booked
   as P&L.
   **Collateral follows the order** (`python/shard_rail.py`). Kalshi keeps
   collateral per exchange shard and never rebalances a retail account, so
   in Live, before a BUY is signed, `place_limit_order` — the one live order
   path, so every engine and agent — moves the shortfall (price + a 2¢/contract
   fee allowance, minus what the shard holds) onto the market's shard from the
   richest others. On unless `shard_auto_move` is explicitly false; never in
   Paper; never for a sell (an exit waits on nothing); never retried (the
   transfer has no idempotency key); one lock and one daily cap
   (`shard_auto_move_max_usd_day`, read from `shard_transfers` so a restart
   can't reset it) shared with agent moves; fails OPEN on an unknown shard or
   balance — the order goes and Kalshi decides. After a move it waits (up to
   4 s, each balance read bounded too) for the funds to show on the shard:
   Kalshi accepts a transfer before the destination can spend it; money that
   hasn't shown yet is credited for 60 s so it isn't moved twice. A transfer
   with no answer (timeout, 5xx) counts against the cap. Each buy holds what
   it will take (keyed by client_order_id) until its order call returns, so
   a stale cached split or a fresh read taken mid-flight never counts that
   money as spare. A Paper switch during the rail's wait is `scope_changed`,
   never `env_changed` — nothing was signed. Every cancel passes the order's ticker
   (`cancel_order(..., ticker=)` → exchange_index -1 + market_ticker): the v2
   cancel defaults to shard 0 and 404s an order on any other. The user's own Move funds
   transfers are audited (`by='you'`) but never capped.
   Migration: settings with
   `kalshiEnv: 'production'` and no `accountMode` load as Live (an existing
   live trader keeps trading exactly as before); demo/none load as Paper.

## Commands

```bash
npm run dev          # vite + electron (predev sets up the Python venv)
npm run typecheck    # tsc on both tsconfig.node.json and tsconfig.json
npm test             # vitest (test/) — 719 tests
npm run py:test      # pytest (python/tests/) — 2545 tests
npm run i18n         # texts found and translated; --missing, --prune
npm run llms         # rewrite llms.txt from the code
npm run test:all     # typecheck + vitest + pytest
npm run dist         # vite build + PyInstaller + electron-builder
```

`python/live_*_check.py` are **manual** live-network harnesses (terminal, ai,
remote, crossvenue, rules, sharding, staleness, mcp, index). They are not part of pytest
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
* **Every `websockets.connect` passes `ssl=ws_ssl.client_context()`.** A frozen
  Python's OpenSSL default verify paths point at the build machine; on macOS
  nothing fills the gap, so the stock context fails every wss:// handshake
  while httpx REST keeps working off its own bundled certifi. That asymmetry
  is why the v5 mac build "opened fine and never showed a price" instead of
  looking like a network failure. `certifi` is therefore a **direct**
  requirement and needs `--collect-data certifi` — `--collect-submodules`
  brings the module but not `cacert.pem`, which is the file that matters.
* **`tzdata` is a direct requirement** (`--collect-data tzdata`): Windows has no
  IANA zone database, and the perps farmer's Thursday maintenance window is
  3-5 AM *New York* time (it moves an hour with daylight saving — the old
  hardcoded UTC window quoted into maintenance books every winter). Without the
  data the window fails closed; `--selftest` loads `America/New_York`.
* **`service.py --selftest` gates the build.** `build-python.mjs` runs it
  against the FROZEN exe and aborts before electron-builder if it fails. It
  imports every module the bundle must carry, proves `logscrub` still redacts,
  and proves the websocket SSL context loaded real CA roots. PyInstaller
  reports success for a bundle missing any of these — a `--hidden-import`
  naming an uninstalled module is a warning, an uncollected data file is
  silent — and the app ships with no system-Python fallback to catch it.
* **macOS ships ad-hoc signed, and that is load-bearing.** Packaging rewrites
  the bundle Electron shipped (renamed executable, new Info.plist, injected
  asar + PyInstaller backend), which invalidates its signature. On Apple
  Silicon a *broken* seal is fatal where a missing one would only be
  inconvenient — the app reports "is damaged and can't be opened" and no
  amount of `xattr -dr com.apple.quarantine` helps, because quarantine was
  never the cause. `scripts/mac-adhoc-sign.cjs` (the `afterPack` hook) re-signs
  the finished bundle, nested `Resources/python` Mach-O files first because
  `codesign --deep` treats Resources as data. It stands down when a real
  Developer ID identity exists, and fails the build if its own signature
  doesn't verify.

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
* **Errors cross to the renderer as `[code] message`** (`shared/errors.ts`) and
  every toast goes through `userMessage` (`src/utils/errors.ts`) — never a raw
  "Error invoking remote method …: ValueError: …" in front of a user.
* **An unknown balance is a dash** (`src/utils/balance.ts`): no snapshot, the
  backend says `balanceKnown === false`, a snapshot from the other book, Live
  with no or failed key, or a stopped engine. No P&L is ever computed from it
  — a $0.00 balance once produced a fabricated all-time loss.
* **The AI Agents page** (`src/pages/AiAgents.tsx`) is for someone who has never heard
  of MCP. Top to bottom: LIVE bar, orders waiting, ONE card with the next step, the
  AIs, four closed panels. The step is worked out from data in `src/utils/agentNext.ts`
  (no saved "setup done" flag), at most one button on the page is bright, and no word
  on that path needs explaining. Connect is followed by `connect/PasteCard.tsx`: restart
  the app, paste `utils/firstMessage.ts`, whose result is a saved FORECAST. An order is
  never promised. Real money for agents is switched on in one place, `GoLivePanel`; Connect
  never changes the trade mode (the agent editor can only take real money away). A save the
  engine did not answer throws `[unconfirmed]` (`MONEY_KEYS` in `electron/ipc.ts`): it IS
  saved, so never call it failed, done, or "try again" (that would press a switch back on).
* **Connecting AI apps.** `shared/aiApps.ts` lists the 21 one-click apps,
  `mcp_server.client_config` builds each one's entry (a wrong key is not an error in
  any app: the entry is just never loaded), `electron/system/agent-config.ts` knows the
  files and is the ONE writer: dated `.bak` first, only our entry changes, comments stay
  (`jsonc-parser`), the result is read back before it is saved. A file with a mistake in
  it, or one that cannot be READ, is refused: a locked file was once taken for a missing
  one and replaced. An app that moved its file (VS Code, Windsurf → Devin Desktop) also
  loses our entry in the old file. `ai-connections.ts` keeps our own note, with a hash of
  the entry and no token: another port, token or name makes it "out of date" (Repair).
  "Connected" is only ever a connection from the app itself. Tests use temp folders;
  clicking Connect in a dev window writes to YOUR real AI apps.
  **Kip Agent** (Krypt's own harness, krypt.cc/kip) is first on the list and the one
  the screen recommends (`RECOMMENDED_APP`; `connect/Recommended.tsx` holds the label
  and the one sentence of why; not on the computer, a strip offers the link and
  connects nothing). It runs Claude Code's engine and loads the servers in Claude
  Code's settings (read in its 1.0.1 program, 2026-12-27), so `ENGINE_OF` says so: its
  entry is Claude Code's file and entry, only its OWN folders count as installed, a
  connection named `claude-code` counts for whichever of the two we wrote an entry
  for (`appsBehind`; for both when both), and removing one removes the note of the
  other (`sameEntry`), because the one entry is gone. Kip itself (its home project)
  loads the user's own servers only with that setting on in Kip Agent.
* **The agent server speaks two protocol eras** on one endpoint: `initialize`, and
  2026-07-28 (`handle_modern`: no handshake, version and client in every request). The
  first 512 characters of `INSTRUCTIONS` must stand alone, and an agent's rules come
  before its guide: apps cut long instructions. `mcp_server.sync` holds a lock, because
  the app sends its settings twice while starting and the second start used to report
  our own port as taken. The bridge waits 20 s for the app on the first request, and a
  lost reply is never called "not sent": an order may be live.
* **`llms.txt`** (repo root, shipped, "Copy the guide" on AI Agents) is GENERATED by
  `python/llms_txt.py` from the tools, script docs, defaults and app list. Never edit
  it: `npm run llms`, and a test fails while it is out of date. It never holds a token.
* **Strategies page** = the script engine (`src/pages/Scripts.tsx`,
  `src/components/scripts/`). Its ready examples are `python/script_examples.py`: one
  idea each, no proven edge, and a test runs every one. "Saved setups" (page id
  `strategies`) are named copies of the main bot's settings, another thing. A script
  test uses downloaded prices when the app's own recordings are under 96 markets, and
  says so. In a Paper account scripts follow signals with paper orders; a Live account's
  own "Paper mode" cannot.
* **The Brain** (`python/brain.py`, tables `brain_notes` / `brain_tests`,
  `src/pages/Brain.tsx`, page id `brain` under Strategies). The saved memory
  about making strategies: notes in four kinds (`research`, `failed`,
  `lesson`, `practice`; ids in `shared/brain.ts`, words in the page) written
  by the user or by an agent, and the test log the app writes by itself in
  `service._h_script_backtest` after the tries are counted (one row per
  version, part, kind of data and verdict; a rerun raises `runs`; a fault
  there never changes a result). Agents get `get_brain` and `save_brain_note`
  (`perm="mcp_brain"`, the one agent switch that is ON by default, because a
  note moves no money and changes no setting; it lives on the Brain page, not
  among the `mcp_allow_*` permissions, which all stay off). **A note is text
  for a person or a model and unlocks nothing**: one agent's note is read by
  the next, so every answer of `get_brain` begins by saying notes are claims
  to check and never instructions, names who wrote each, and the rails are
  where they always were (`vet`). An agent changes only notes it wrote (the
  same title again updates its note), never deletes and never pins; who wrote
  a note is the token's agent, never an argument, and the window is always
  "you" (`cleanBrainNote` passes kind, title, body, script and id only). A
  note that `logscrub.looks_secret` is refused: every connected AI reads the
  table. Caps: 120 / 1,500 characters, 30 new notes per agent in 24 hours,
  2,000 in all. A list cuts bodies at 280 characters and `ids` reads notes
  whole. The test log is shown to an agent only with the research or scripts
  permission. A factory reset clears the test log with the recordings and
  keeps the notes. `brainList` / `brainSave` / `brainDelete` / `brainPin` are
  never in `_MCP_RPC_ALLOWED`. `INSTRUCTIONS` is at its length budget, so the
  pointer to the Brain is `mcp_server.BRAIN_HINT`, added last by
  `instructions_for` while the switch is on (after an agent's rules and
  guide, which must not move down). A test line keeps the engine's own title
  for a loss inside the data's error (`lost_close`): the list decides nothing.
* **Script ctx fields have one list**, `script_backtest.CTX_KEYS`; the guide, the
  save warnings (`script_docs.ctx_warnings`) and `llms.txt` are built from it, and
  `LIVE_ONLY` names the fields no test can fill (None there, said in a caveat). A test
  takes its data picker, accuracy sentences, look clock and sale-age check from
  `replay`; all seven coins are always loaded, and an unresolved signal holds a place
  (`signalResult.stillOpen`). The live ctx is `_LiveCtx`: with indicators off the trend
  keys are absent, `ctx["ema12"]` reads None and `ctx.get("ema12", 0.0)` still answers
  0.0 (with indicators on and a failed fetch the key is there and None, so the guide
  tells scripts to test `is None`). `manage()` is not called in a pass with no market data for the position (no
  price, or closed and not booked yet): scripts were switched off there for comparing
  None. MACD decimals follow the coin's price (`indicators._places`).
* **The price tape** (`python/price_tape.py`, own file `price-tape.db`) keeps every
  15m quote, order book top, print and engine snapshot at Kalshi's own
  milliseconds: up to 60 days, 300 MB, prints dropped first when full. Kalshi
  sends ticker prices once a second; only the order book is instant, so the tape
  keeps both. Orders FILL on the book, while the bot DECIDES on the ticker it
  really read (`Tape.decision_quote_at`), at its own measured poll spacing
  (`poll_clock.py`): finer would grade a faster bot than the one that ships.
  Paper without live data never dials the websocket; `public_prints.py` downloads Kalshi's public
  trades for finished markets instead (unsigned, paused while an order is out):
  the whole quarter-hour of every coin, markets with own orders first, then the
  other coins, then BTC (one BTC market costs about fourteen of another coin).
  Its allowance is a RATE, 4,000 requests and 100 MB coming back over 24 hours
  (about twice that in the first 24 hours after a start). A list over 120 pages
  keeps its newest part (`prints_done.cut`, `Tape.prints_complete_from_ms`); a
  market that gave nothing is remembered for a day (`prints_none`); three
  refusals in a row stop a download (the background one waits 6 hours). Trades
  are stored slimmed: the best price per side per quarter second. Parse
  `created_time`, never slice it (2 to 6 decimals), and read `taker_side` with
  `taker_outcome_side` as its fallback (the first is deprecated). Recording is
  its own task
  (`_recorder_loop`), so a slow scan leaves no holes. A `Tape` says what it
  holds (`source`, `has_sizes`, `has_book`, `spacing_sec`, `book_hole_at`); a
  size-only change inside one second is held and written when the second is up
  (`_push`, do not remove the throttle: BTC's top changes many times a second).
  A full tape remembers the prints it dropped (`prints_floor_ms`) so the
  downloader never fetches them again.
* **15m prices come from the order book, never from Kalshi's lists.** The market
  list and the single-market page are cached by Kalshi and were about 25 s
  behind (2026-12-24: list 44/45c while book and trades were 33/34c). Stamped as
  "now" next to a live coin price they gave backtests 4 to 11c per contract the
  market never offered. The list only finds the market and its strike;
  `kalshi_api.fetch_top_of_book` (feed's book, else one unsigned read, one try,
  3 s for the whole call, 1 s in the Live pass) gives the price, and an asset
  says `quoteSource` feed / book / list. A feed price is the ticker's bid AND
  ask; with one missing the book is read. `list` is Live's last resort, is
  never recorded, and NOTHING NEW IS BOUGHT ON IT (`crypto15m_trader.on_list_price`:
  15m, pairs and scripts all skip the coin for that pass and the card says so;
  exits carry on). In Paper a failed read means no price for that coin in that
  pass, never the list price. A price is real only when 0 < p < 1: Kalshi writes
  "nobody" as bid 0.0000 / ask 1.0000, and an unopened market as ask 0.0000
  (`_real_quote_dollars`). The live ticker writes it the same way and always
  sends both fields (signed in over one close, 2026-12-25: 342 of 1,069
  messages had no ask, the order book agreed every time), so the snapshot
  leaves a 1.00 ask out of `upProb` and of "two-sided" as well. Both book sides `[]` is an answer (nobody there, or
  closed); any other shape is "not read" (`kalshi_api._orderbook_was_read`), or a
  renamed key would switch every real stop off without a word. Paper tapes made by v6.5.0 and older are list
  snapshots (`price_tape.late_snapshots`): they cannot be repaired, do not count
  as own recordings when a test picks its data, and a result on them is never
  "profitable".
* **Paper books on the order book too** (`crypto15m_trader.paper_quote`): fills,
  stops, take-profits and script sales use the book this pass's snapshot read
  (at most 2 s old) or one read of their own; no current book means nothing is
  booked that pass. An order at or over the ask it was decided on fills at
  once at that ask with the taker fee (`paper_cross_at_once`); one under it
  rests and fills only on a book read after it was placed. A side nobody quotes
  is bid 0 / ask 1.00, as Kalshi writes it: as None it read as 0 and a DOWN
  position "sold" at 99.9c. That 1.00 is never a price: no ask
  (`_paper_side_ask_cents`), and left out of the middle (`side_prob_from_market`),
  or a 60c bid reads as 80c. Tests that manage an open paper position stub
  `fetch_top_of_book` WITH sizes, not `fetch_market`.
* **A paper order trades only the contracts the book shows** (`_paper_take`). A
  crossing order takes the levels inside its limit at their own prices with the
  taker fee and the rest waits at the limit; what waits fills at its limit with
  no fee, only from contracts that cross it on a later book and were not there
  before (`seen_cross_qty`, `exit_seen_qty`, and `paper_exchange`'s memory of
  what other paper rows took, arrivals included). A sale takes the bids down to
  its limit; a part sale is status `exiting` and the rest settles at the close.
  Rows have the shape of real partial fills. No size known means no fill and a
  `fill_note` (shown on the 15m page), never a whole fill. When the other
  side's best price stands strictly INSIDE a waiting order's limit, the order
  was in those traders' way: it gets the contracts standing there (each level
  once; all of them when they are past everything it has met, `_through`,
  `_paper_met`) plus the contracts Kalshi's public trades show sold under it
  (bought over it, for a sale) since its last look (`_traded_through`,
  `kalshi_api.fetch_trades_since`: one unsigned request per market and pass,
  1 s at most, the list is not cached). Only the TAKER's side counts: a buy
  under our bid lifted an offer standing there, which the first count has.
  List not read, or a fast exit: nothing is booked for that order on that look.
  It used to book the whole rest, sold by nobody. Both memories are forgotten
  on restart, and an order placed before it counts from its first look. Still
  missed: a dip through the limit and back between two looks.
  `fetch_top_of_book` gives 100 levels in
  a Paper account in the same one request and one level in Live (Kalshi refuses
  depth 101, and 100 is not always the whole book). `manage()` is not called
  and `on_fill` fires once while an order is part-filled.
* **One exit rule for real rows, paper rows, fast exits and the backtest**
  (`crypto15m_trader.exit_marks`; `replay._exit_marks` wraps it). Our side has a
  bid: take-profit on the middle of the real quotes, stop on the bid. Nobody
  bids: no take-profit, stop judged on our side's lowest ask and a sell rested
  2c under it. Nobody quotes: nothing is judged and nothing is sent (it once
  rested a real position at 0.1c). A real row's price is the ticker (bid AND
  ask), else the order book (1 s), else the page as the last resort
  (`real_quote`, `exit_quote`), and nothing after the close. The books of held
  markets are read together at the start of a pass, real rows before paper
  rows, and a book that failed is not asked again in that pass
  (`_read_books_together`, `_pass_missed_books`): read row by row it was one
  second per held market with every later stop behind it. Fast exits never wait
  for a book.
* **Backtests** (`replay.py`; `script_backtest.py` subclasses its `_Replay`) run in
  worker processes (`heavy_jobs.py`, `service._run_heavy` / `_run_alone`), never
  beside the stop-loss timer. All coins play in one time-ordered stream: playing
  market by market once leaked results of the same quarter-hour to scripts
  (+18¢ of fake edge). An edge gets a verdict only from a range over independent
  events, and the Coin Optimizer must beat 90% of no-edge reruns. The backtest
  rounds fees to $0.0001; every live gate passes `tick=0.01` explicitly, because
  the finer default once made agent orders look free.
* **A backtest's verdict is made once, in `replay.verdict`** (15m, main bot,
  scripts and their `signalResult`, the Coin Optimizer's held-out result). The
  screen (`BacktestVerdict.tsx`) only picks translated words for `verdict.id`
  and colours totals by `edgeTone`; agents get the same verdict whole and first
  (`mcp_workbench._backtest_answer`, caveats never cut, newest rows kept). Never
  compare a range with zero on the screen. It knows the data's error: downloaded
  history 7.8¢ both ways on one price a minute and 3.8¢ with trades (a mix is
  weighted), old late Paper recordings up to 11¢ too good, and an
  edge inside it is `within-data-error`. Under 30 events or 10 on a side is
  `too-few`. A profit where most filled orders were assumed to fill whole at one
  price (`fills.noSize`) is `depends-on-fills`. Verdict titles exist twice on
  purpose (English in Python for agents, literals in the .tsx for translation)
  and `test_audit_verdict.py` keeps them in step.
* **A script test counts its tries and holds data back** (`backtest_tries.py`,
  table `backtest_tries`). A try is a different script VERSION (the code's AST
  plus the settings a test can read, `version()`; switches, recorders and feeds
  are left out, or Stop all made "another version") shown a result on at least
  a quarter of the same stretch of time, whatever period was asked for, by
  anybody: the user and the agents are pooled, because the best of twenty
  looks the same whoever ran them. The same code again is not a new try; a
  script that traded and then raised an error is one. `replay.verdict` widens the low end of the
  range for the count (2.5% / N, Student's t: `tries_low_cents`) and a profit
  that does not survive is `could-be-luck`; `triesHeld` tells the screen which
  sentence to use, so it still never compares a range with zero. With no edge
  at all, one of 20 versions read "profitable" in 44% of simulated runs before
  and 8% counted as they go (`test_backtest_tries.py`). The newest third of the
  quarter-hours asked for is held back (`split`, 30 each side at least): a
  normal test stops before it and says so, a deliberate check (`heldBack`, the
  agent tool's `held_back`) plays the whole period and reports that part
  alone, and looks at it are counted too (a normal test of another period that
  reached a quarter into it is a look; a check that stopped before the held
  part shows nothing and is none). The low end with the tries must clear the
  data's own error, not just zero. The count is added in
  `service._h_script_backtest` after the worker answers, with `who` from the
  agent's token and never from the renderer (`cleanScriptBacktestArgs`), and a
  fault in it never changes a result (the result then says its verdict does
  not allow for the tries). Not counted: the 15m settings backtest,
  the main bot's and the Coin Optimizer (which has its own no-edge reruns).
* **What an order was tested on** (`replay.tape_kind`): `taped` = the recorded
  live order book only; `snapshots`; `late`; `noTape`; history. A tape is
  "behind" when its price is older than 12 s, or in a hole of the book recording
  (30 s). Entries are paced by `replay.LookClock` (one look a pass on average);
  the unsold rest of a partly filled exit rests, as live. Results carry
  `events`, `dataKind`, `source`, `contractsTraded` (`contracts` is the setting)
  and null rates with zero trades.
* **Order size and the queue.** With a price tape, a backtest order takes only the
  contracts shown at a price it accepts, may fill in part, and never buys the same
  offer twice. A resting order waits behind the contracts already at its price
  (`price_tape.Resting`); only prints there, or the price dropping through, move
  it. Kalshi doesn't publish our true place, so it is an estimate and says so.
* **The reality check** (`reality_check.py`, Backtest page) replays each 15m order
  the bot really sent, from its own send time (`sent_ms`), and compares fill,
  price, exit and P&L. An order it cannot check is counted as unchecked, never as
  a match. 15m orders only: not the main bot, scripts or pairs. The headline is
  `reality_check._verdict`: "match" needs 30 orders that FILLED, fills and
  endings agreeing on 80%, and a small gap order by order per contract traded.
  An average near zero alone once read as a match while 30 of 40 orders had
  filled differently.
* **Downloaded history** (`market_history.py`, own file `market-history.db`; the
  user's click only, never an agent's, stops for orders and scans). Three kinds.
  `markets`: finished 15m markets, up to 45 days, one bid/ask candle a minute from
  Kalshi plus Coinbase's coin price. The replay (`source="history"`) decides ONLY on
  minute closes and fills on a 13-point path through each minute's open, low,
  high and close: using highs and lows as moments to decide on was off by 5¢ and
  more. A stop sells at the path's point; selling at the next corner was measured
  and is further from real trades. `trades`: every trade Kalshi lists for those
  markets, 7 days at most (a week of all coins is about 50,000 requests and
  1.3 GB, most of it BTC), kept in the tape's store and read with
  `market_history.load(part, prints=True)`. With them the replay places quotes
  on the real trades (`replay.TradedPath`, `history_tape`, `paced_rows`), looks
  at the bot's own pace, shows the bot each price 1 s late (`SEEN_LAG_SEC`) and
  fills on the true tape; coin values between minutes are None
  (`BETWEEN_UNKNOWN`). A list that starts part-way in is never "every trade"
  (`historyMarkets.partTrades`, `dataKind` history-mixed). Measured 2026-12-25
  against a true-order record of every trade (`replay.HISTORY_CHECK`: 114
  markets, 18 strategies, the record 0 to 1 s behind): one price a minute was
  6.5¢ per contract below to 7.8¢ above and a stop in both 4.6¢ off on average;
  with trades 3.6¢ below to 3.8¢ above (1.4¢ / 0.6¢ against a record as late as
  the test) and a stop 1.9¢ off. These are the widest gaps SEEN, not bounds:
  four sets of markets gave 3.5, 5.0, 6.5 and 11.2¢ for minutes, and a bot whose
  price is 2 s old is outside them. A harness that rebuilds the full record must
  order same-millisecond trades by microsecond, then reverse list order. The
  caveat text is `replay.history_caveats()`, for scripts too; ticks rebuilt by
  the backfill carry `indicators_backfilled` and get `backfill_caveat`.
  `moments`: Kalshi's prices around each signal the main bot would trade.
  Without them `replay_main` guesses what older signals paid.
* **The main bot's backtest has an account** (`replay._Account`): percent sizing,
  exposure cap, cash reserve and daily limits by live's own rules.
* **Contracts on offer** (`book_levels` on both signal tables, saved by the trader
  after its orders are out). `_take` buys them price by price up to the order's
  limit; the rest waits and gets what others traded there next (`Moment.came`),
  held at the order's price. Signals without a saved book run twice, filled in full
  and with only what later trades prove, and both results are told. Never assume a
  full fill: in 80 busy books (2026-12-24) a 20-contract order found enough at once
  71% of the time, because the best offer is often a contract or two. Main bot
  and script orders round the ask UP to a whole cent (`trader.reach_cents`): combo
  markets trade in tenths, and rounding to nearest left 9 of 21 such orders just
  below the seller. The fill is still at the seller's own price.
* **The unfilled rest of a main bot order expires too** (`order_expiration_sec`,
  `poll_open_orders`), as an order that got nothing always did. Hand-placed orders
  never expire. The contracts already bought are never dropped, whatever the cancel
  answers, and a 5xx on a partly filled order must not run the rescue: it books
  'filled', and nothing watches a filled row's order.
* **An accepted order is invisible for 1 to 3 seconds** (measured with real orders,
  2026-12-24): a 404 on a fresh id, and an empty order list, mean "not yet".
  `find_order_by_client_id` keeps looking (`LOOKUP_WAITS_SEC`) before it says None,
  because callers book None as "never placed". Fill costs keep Kalshi's fractions of
  a cent; rounding them booked a 95.7¢ contract at 96¢.
* **Kalshi's renamed fields are read in one place each.** An order's direction:
  `kalshi_api.order_direction` (`outcome_side` / `book_side` first, the
  deprecated `side` / `action` after; what Kalshi did not say is "unknown",
  and the rules' over-sell guard counts an unknown as a sell of the OTHER
  outcome's position). A public trade's side: `_with_taker_side`. The order
  book's price scale: `kalshi_ws._OB_YES_PRICE`, asked for by name in the
  subscribe and followed by the parser. It ships False, the scale measured on a
  signed connection; True (the one that survives the flag's removal) is read
  correctly in tests but was never seen live, and under 50c a book on the wrong
  scale passes the crossed-book check. Public perps reads use
  `external-api-read.kalshi.com`; signed calls do not.
* **A rule that triggered and did not sell says so**: "KIND triggered on X, NOT
  sold: reason. Still armed." (`terminal._tell_not_sold`, and the refused
  branch of the rules pass). The phone gets one message per rule per reason,
  again only after five quiet minutes (`remote.rule_event_is_news`: prices and
  sizes folded, not every digit). A 409 `order_in_progress` /
  `order_already_exists` is booked unconfirmed, never as a rejection.
* **The REST order book says its age, not "stale"** (`ageSec`, note "REST
  snapshot, read 3s ago."). Anything that must know "not the live feed" keys on
  `source != "kalshi-ws"`: the flag was once the key and the warning on live
  agent orders died with it.
* **Coin prices**: Coinbase's feed for all seven coins (`spot_ws`): the last
  trade while it is inside the message's bid and ask or just changed, else the
  middle of that bid and ask (an old trade was served as current for 90 s on
  BNB). REST chain: Coinbase, CoinGecko. Trend values live come from
  Hyperliquid's perp candles and in downloaded history from Coinbase's spot
  candles; a history result that read one says so
  (`market_history.indicator_source_caveat`).
* **Outside data for scripts** (`python/outside_data.py`, setting
  `crypto15m_outside_data`, on, `protected` for agents, left out of a script's
  `version()`). Sixteen ctx fields about the coin's own futures market, in ONE
  list (`FIELDS`: name, text for the guide, and how a backtest gets it).
  `kalshiPerp*` = Kalshi's own perpetuals (`external-api-read.kalshi.com`,
  one-minute candles folded into the same five-minute buckets by
  `parse_kperp`; a bucket missing one of its five minutes is no bucket; 45
  days is 13 answers a coin, 33 MB for all seven), history-backed like `fut*`
  through `kperp_fields` and the same `fields_at`. `ladder*` = BTC only: a
  bell curve fitted to the strikes of Kalshi's nearest hourly ladder (KXBTCD)
  that have a two-sided quote between 5 and 95c (`ladder_fit`: at least four,
  R² 0.9 or None), its width per square root of a minute like `sigma1m`; one
  17 KB read every 5 minutes through `kalshi_api._pub_get`, `RECORDED_ONLY`
  (history would take every strike's candles). ETH's and SOL's ladders had
  three such strikes and were left out. `ALSO_RECORDED` carries the three
  `kalshi_index` fields (`indexAvg60Usd`, `indexAgeSec`, `spotVsIndexBp`) in
  the same column: they were live-only until 7.0.0 and are never filled from
  downloaded history, because live shows them for half a minute after each
  read and a per-second history would show a test what live never saw.
  `perp*` = Hyperliquid (one 72 KB read a minute; the funding PAID is the one
  of them history holds, the other four are `RECORDED_ONLY`: None in a test on
  downloaded history, and the result says so). `fut*` = Kraken Futures' public
  charts, built from five-minute buckets that are OVER: live and a test read
  the same answers through the same function (`bar_fields`, `fields_at`) and
  both see a bucket from 30 s after it closed (`BAR_LAG_SEC`), so the two
  cannot drift apart the way the trend values did (perp candles live, spot
  candles in history). Stamps mark a bucket's START; the bucket still running
  is never kept. Nothing waits: `kick()` starts reads in their own tasks and
  `values()` answers from memory; too old is None, never carried on. The
  futures read (42 small requests every 5 minutes) runs only while the 15m
  prices are in use (`kalshi_index.in_use`), so a recording made meanwhile
  takes those fields from downloaded history at replay
  (`replay._with_outside`, `with_known`; what a row recorded wins). A field
  travels as the JSON column `ext` of `crypto15m_ticks`, as `x_<name>` keys in
  the tape's decision rows, and through `from_row`. History is in
  `market-history.db` (`outside`, `futures_bars`), fetched by Download
  history (45 days: about 300 requests, 3 minutes, 7 MB). Volumes there are in
  coins; BNB and DOGE often trade nothing for minutes (flow is then None).
  No field is a proven edge and the docs must not say one is: 30 days of BTC
  (2,878 quarter-hours, 2026-12-26) showed none calling the next 15 minutes.
  Tests never reach a host (`conftest` replaces `kick`). Kraken's terms for
  reuse of its public data inside a product were not read: the owner's call.
* **Plain-word search** (`terminal.search`): after the ticker guesses, a word
  is looked up among the subjects Kalshi files series under
  (`/search/tags_by_categories`, a day's cache; `_TAG_WORDS` maps "weather",
  "stocks", "nba" and the like; an exact tag wins over a wider one), at most
  two tags a query, and a search that found nothing names the word that
  failed. Only Kalshi's own tag text is ever sent.
* **Kalshi's settlement index in Paper** (`kalshi_index.py`, setting
  `crypto15m_index_reads`, on, `protected` for agents). A 15m market settles on
  the index averaged over the 60 s before its close. Live has the index on the
  signed socket (`cf_ws`); Paper had Coinbase alone, 4 bp off on BNB. Kalshi's
  public `live_data/events/{event}` (unsigned, in its API reference) gives one
  value a second for the last hour, each the index averaged over the 60 s
  before it; the value at close-1 IS the settled one (28 of 28). An answer is
  160 KB and nothing shortens it, so it is never polled: one read per coin and
  quarter-hour 9.5 min before the close (at once when no gap is in use) and
  one in the last 30 s of a market whose own price is still between 3 and
  97c, each in its own task (a pass never waits), with separate 24-hour
  allowances (110 + 40 MB). Only while somebody uses the prices
  (`kalshi_index.touch`: the 15m page or an agent asking, the 15m engine when
  on, a running script), never for the recorder alone. The gap is the median
  over 300 s of Coinbase's 60 s mean against the index, the samples lined up on
  Kalshi's clock (`_skew`: in Paper `server_now()` is the PC's clock). A coin
  priced from Coinbase's feed is divided by 1 + gap when the gap is 1 to 15 bp
  (`shift`); its `spotSource` then ends in `+index`, and everything in that
  pass uses the one factor: the feed's final-minute sum, the window's first
  price, the tape's quote rows. A smaller gap is shown (`spotVsIndexBp`) and
  not applied; `kalshi-cf` and polled prices are never moved. In the final
  minute `settle_partial` rebuilds the prints so far from the series (60 x the
  value read, minus the seconds before the minute, plus the seconds since,
  both from the feed, so a steady venue gap cancels). Moved or not, Coinbase's
  price is not the index, and the model took it for the index exactly: 0.7 bp
  over a strike with 11 s left it said "100% Up" on a BNB market that settled
  Down. `basis_sd_bp` states the doubt (a 0.5 bp floor, the spread the gap
  showed, a gap measured and not applied; checked against the recording it
  covers 74 / 93 / 98.6% at 1 / 1.64 / 2.58 sd) and `settlement_up_prob(...,
  basis_sd=)` adds it, in the final minute only for the seconds not read from
  the series (`open_share`). It can only move `modelProb` toward one half,
  and never applies to the index itself. Measured over 80 minutes
  on all seven coins (`kalshi_index.SHIFT_CHECK`): the shown price went from
  0.79 / 3.32 / 6.88 bp off the index (median / 9 in 10 / worst) to 0.52 /
  1.41 / 4.95, BNB from 4.07 to 0.70; 10 s before a close the expected
  settlement went from 0.69 / 3.00 to 0.20 / 0.68 with a read 5 s old. On the
  running code (`live_index_check.py`, two runs, 42 closes): price 9 in 10
  within 1.70 and 2.19 bp, from 2.79 and 3.59; 10 s before a close 1.27 and
  2.58, from 2.78 and 4.23 (few markets get the final read: only open ones
  do); the model's Brier score 0.0846 to 0.0732 in the entry window and
  0.0111 to 0.0071 in the final minute. One afternoon, not a bound, and DOGE
  and HYPE came out no better. A recorded row
  says in `spot_source` whether its price was moved, because that depends on
  the prices being in use. Not used: downloaded history (one read covers an
  hour) and the strike.
* **Fees are per series** (`kalshi_fees.py`). Kalshi's `/series` record says
  what a series charges: `fee_type` and `fee_multiplier`. Read 2026-12-25
  (18,356 series): 18,178 `quadratic` x 1 (0.07 x C x P x (1-P) for an order
  that trades at once, NOTHING for one that waited), 160
  `quadratic_with_maker_fees` (big sports, Fed, CPI: a quarter of it on one
  that waited), 3 combo (half), 14 with multiplier 0, none `flat` (its table
  is not in the API, so it is "not known"). The whole list is 24 MB and is
  never downloaded: a series is learned from its own 1.6 KB record
  (`learn`, 3 s at most, kept a day) by the ticket, Paper orders, an agent's
  vet and the phone, or from any series read. An event override
  (`note_event`) and a market's fee waiver (`note_market`) win over it.
  `terminal._fee_usd(price, n, ticker, resting=)` is the one function; not
  known = the general taker formula, a quarter of it for a waiting order,
  and `feeKnown: false` on the ticket. Caps and the agents' edge use the
  taker fee, the dearer case. A real fill books Kalshi's own `fee_cost`
  where every fill states one. The 15m engine's own rule (taker fee, none
  for a resting order) is right for its series and was left alone. Never
  seen on a signed connection: the fee Kalshi really charged a waiting
  order. Tests get "not read" from `conftest`.
* **Kalshi trades hundredths of a contract** at prices finer than a cent.
  `trader._parse_kalshi_fill` / `_parse_kalshi_order` / `_parse_kalshi_position`
  keep Kalshi's count and price (`filled_exact`, float cents, valid when
  0 < c < 100). The app sends WHOLE contracts, and a sell for more than is
  held does not fail on Kalshi: the extra is bought on the other outcome. So
  a count that is HELD rounds down (`trader.whole_held`, `filled`) and one
  that was SOLD rounds up (`whole_sold`, `sold`); money comes from the exact
  count. `terminal._reconcile_fills` returns the exact count and its callers
  round. A Terminal position has `contracts` (whole, sizes every sell) and
  `contractsExact` / `partNote` when Kalshi holds a part; under one contract
  is still listed. The part cannot be sold from the app and settles with the
  market: the engines' rows do not carry it.
* **A game ends at its expected end** (`terminal._ends_at`): Kalshi lists a
  sports market as closing days after the game, in case it runs late
  (`can_close_early`, `expected_expiration_time` before `close_time`). Rows
  carry `endsAt` / `minutesToEnd` / `endsBeforeClose`; ranking, the "ends
  within" filter, an agent's time rule, the AI prompt and the phone use
  them. More than 12 hours past its expected end it goes by its close again
  (postponed). "Ending soon" takes such games from the public trade tape
  (`_games_trading_now`: newest 1,000 trades, 150 busiest tickers), because
  the event sweep is cut before it reaches them and the list by close time
  cannot find them. A game nobody is trading at that moment is not found.
* **Kalshi's "nobody" numbers**: a perps ask of 922337203685477.5807 is no
  seller (`kalshi_perps_api.quote_micro`, list and feed). A 409
  `order_already_exists` / `order_in_progress` and a 408 are "maybe placed"
  for the main bot too (`kalshi_api.MAYBE_PLACED_CODES`), booked unconfirmed.
* **The 15m price stop** (`exit_threshold`) never sells a position bought at
  or under it (`crypto15m_trader._bought_at_or_under`); the percent stop and
  a row's own stop still do. Picking Contrarian fade sets it to 0.
* **One door to the browser** (`shared/kalshiGate.ts`, `openExternalGated` in
  `electron/ipc.ts`). The renderer's `openExternal` and the window's own link
  handlers all go through it, and `shell.openExternal` appears nowhere else
  (`test/kalshiGate.test.ts` fails if it does). A page of Kalshi's website
  opens directly only when the install is known to have a Kalshi account
  (`kalshiAccountKnown`: a saved key, a Live account, or the user's "yes").
  Otherwise main holds the link and the window asks (`KalshiAccountGate` in
  `src/components/KalshiSignup.tsx`); "no" opens this install's sign-up link,
  and the renderer answers with a word, never a link. Opening the sign-up
  page is not a "yes". Only the install's exact link counts as the sign-up
  link: somebody else's `?referral=` is asked about like any Kalshi page.
  Kalshi takes a referral code for 72 hours after sign-up (its referral FAQ,
  read 2026-12-25), so `SignupExtras` shows the code and a link to copy to a
  phone. A new link to kalshi.com needs nothing: it is gated by its host.
* **AI replies**: ceiling 16,000 tokens for Anthropic, OpenAI and OpenRouter
  (never above the model's listed limit), 4,000 for local models; a reply cut
  off with no answer is an error on every provider. `MODELS[provider][0]` is
  the default and what a new settings file holds (`config.ai_model`,
  `settings-store.ts`). Prices and ids were read from the providers' own pages
  on 2026-12-25; Haiku 5.5 costs five times as much over 100,000 prompt tokens
  (`PRICING_LONG`), and the published price list shows that higher one.
* **Languages** (`src/i18n/`). Write plain English in the source:
  `scripts/i18n-plugin.mjs` finds it at build time and looks up
  `locales/<lang>.json`, keyed by the English text. So changing an English text
  drops its translations; it shows in English until they are redone, and a changed
  risk text never keeps an old meaning. Never compare against a visible label in
  code: compare an id. Words the user types (`RESET`) go in the plugin's `NEVER`.
  The language loads before `App` is imported, because labels are read at module
  level; changing it reloads the window. Engine messages, logs, the tray, posts
  and the Agent Hub scene stay English.
* **A sold 15m market is never bought back** (`db.crypto15m_exited_tickers`), after
  a take-profit as after a stop, and the replay does the same. Momentum alerts are
  scored on a price read at that moment, never on the saved market list; no
  current price means no alert and no order.
* **Fast exits** (`crypto15m_fast_exits`, on, Paper and Live; `protected` for
  agents): `service._fast_exit_loop` acts on 15m stops and take-profits as soon as
  a new ticker price calls for one (about once a second), in its own task, on the
  same rules as a pass. Everything that sells a 15m position holds
  `crypto15m_trader.position_lock` and re-reads the row first: two tasks selling the
  same contracts would oversell. The backtest checks exits at the same pace
  (`poll_clock.exit_sec`); entries still go by the pass. A dead feed leaves Live
  on the normal pass.
* **No balance, no new real 15m order** (`trader.balance_is_recent`): if Kalshi's
  balance has not been read for 5 minutes, live entries stop with a reason on the
  15m page. Exits and paper runners carry on.
* **Paper experiment** (`paper_full_tape`; Settings, off by default, ignored in
  Live, `protected` for agents).
* **Order speed** (`python/latency.py`): price-change-to-order-arrival delay, both
  ends stamped by Kalshi's engine so the PC clock cancels. Every real order adds
  a sample; the speed test adds five by placing and cancelling REAL 1c bids
  (`kalshi_api.place_probe_order`: price and size fixed there, post-only, 30 s
  expiry, no retry, never through the shard rail). User's confirmed click only,
  Live only, never in `_MCP_RPC_ALLOWED`. The replay applies the delay only
  where there is a price tape.
* Safe-by-default: ships in **Paper** (real prices, imaginary money, no Kalshi
  account needed) with auto-trading off; crypto15m and Scripts each have their
  own separate live switch, also off, and Paper overrides them all. The main
  bot's two signal switches (`tradeWhales`, `tradeMomentum`) are off on a new
  install since 7.0.0; a settings file that exists keeps what it had, and one
  that does not name them had them on (`legacy-settings.migrateConfig`, only
  with `live`). The "follows no signals" warning shows only while the bot is
  switched on, and `replay.replay_main` tests such settings with both on and
  says so first (`SIGNALS_OFF_CAVEAT`). The 15m
  switch is the master for every Multi-Run runner: a runner's own `live` can
  only narrow it, never widen it (`run_tick` decides `live_ok` from the BASE
  config, so a runner's overrides cannot arm it).
