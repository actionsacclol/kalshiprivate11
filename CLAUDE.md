# Krypt Trader

Electron + React desktop app for trading Kalshi prediction markets. A Python
backend does all market work; the renderer never talks to a network directly.
MIT, local-first, currently **v6.5.0 (beta)**.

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
  before anyone sizes off a model: does it beat the price?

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
   back, a fair value outside 1..99 becomes `None` and a verdict with no number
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
   polls just `autopilotStatus` and, for the Council, `aiScoreboard` (both
   local, no network). The user's own agents are crew/seats only when a real
   call or forecast arrived; a Council seat with no forecast on the market
   shows "—", never a number. A NAMED agent (shared/agents.ts) is keyed by
   the `agentId` its token resolved to and drawn with its config name, emoji
   and colour (`hubAgentIdentity` in `src/utils/agents.ts`); an event without
   one, and the un-renamed Default agent, keep the client/model identity.
   `byForecaster` splits by agent so its seat quotes only its own calls; a
   guide phrase on a seat is digit-free, so a seat's only number is its
   forecast. No timer creates work: a room with no event
   idles, and `test/hubActivity.test.ts` pins it. *Walk* (`src/hub/walk.ts`,
   first person in the Spaceship and Council) is a camera and nothing else:
   collision and the EXIT doors are pure geometry from `layout.ts` /
   `room.ts` (`test/hubWalk.test.ts`), and it reads no state the scene didn't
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
   so a new engine that forgets to route still cannot sign. Paper never dials
   the websocket (its handshake is signed); market data is public REST. The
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
npm test             # vitest (test/) — 478 tests
npm run py:test      # pytest (python/tests/) — 1421 tests
npm run test:all     # typecheck + vitest + pytest
npm run dist         # vite build + PyInstaller + electron-builder
```

`python/live_*_check.py` are **manual** live-network harnesses (terminal, ai,
remote, crossvenue, rules, sharding, staleness, mcp). They are not part of pytest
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
* **Writes into another app's config** (one-click Add for Claude Desktop, Claude
  Code, Cursor, Codex, ChatGPT desktop, Windsurf, Gemini CLI, VS Code, OpenCode —
  `electron/system/agent-config.ts`; the backend builds each app's own entry
  shape in `mcp_server.client_config`, since a wrong key is silently skipped) take a timestamped `.bak` first, keep
  every other entry, and refuse a file they can't parse. Tests use temp dirs.
* Safe-by-default: ships in **Paper** (real prices, imaginary money, no Kalshi
  account needed) with auto-trading off; crypto15m and Scripts each have their
  own separate live switch, also off, and Paper overrides them all. The 15m
  switch is the master for every Multi-Run runner: a runner's own `live` can
  only narrow it, never widen it (`run_tick` decides `live_ok` from the BASE
  config, so a runner's overrides cannot arm it).
