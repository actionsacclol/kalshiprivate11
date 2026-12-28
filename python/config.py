from __future__ import annotations
from typing import Any

import rules


DEFAULT_CONFIG: dict[str, Any] = {
    # Paper | Live — the app-wide account mode, and the MASTER switch over
    # every engine. Paper reads Kalshi production's real prices and trades an
    # imaginary bankroll (paper_exchange / paper_book); no engine, agent, rule
    # or phone order can send a real order while it is "paper". Live is the
    # deliberate switch, and each engine's own live switch can only narrow it.
    # A personal key: never exported in, or applied from, a profile.
    "account_mode": "paper",
    # The paper account's starting balance. Reset puts the book back here.
    "paper_bankroll_usd": 1000.0,
    # Paper: sign in to Kalshi's market-data connection with the saved key
    # (kalshi_auth.sign_data_feed_handshake: the connection's opening and
    # nothing else), for the real settlement index, the live order book and
    # every trade. Off until the user switches it on. Personal, like the mode.
    "paper_live_data": False,
    # Live only: before a buy, move the shortfall onto the Kalshi exchange
    # shard the market trades on (shard_rail.py) — collateral is per shard and
    # Kalshi does not rebalance retail accounts. Moves are between the user's
    # own shards; the daily cap bounds the automatic and agent ones together.
    "shard_auto_move": True,
    "shard_auto_move_max_usd_day": 1000.0,
    "enable_trading": False,
    # Auto-request Kalshi's Advanced API usage level (3x order throughput, free)
    # once the account is eligible (>=1 API-placed order in the last 100). Purely
    # a rate-limit grant — no cost, no trading-behavior change. Disclosed; off = leave it.
    "auto_upgrade_api_level": True,

    # Off on a new install since 7.0.0 (electron/system/settings-store.ts says why).
    "trade_whales": False,
    "trade_momentum": False,
    "trade_convergence": False,

    "min_edge_pts_whale": 5.0,
    "min_edge_pts_momentum": 5.0,
    "min_confidence_whale": 55.0,
    "min_confidence_momentum": 55.0,
    # Subtract the Kalshi taker fee (~0.07·p·(1−p), in cents/contract) from a
    # signal's edge BEFORE comparing it to the min_edge gates, so "edge" means
    # net-of-fee edge. Off = legacy gross-edge gating (near 50c the fee alone
    # is ~1.75c — a "5pt" gross edge is really ~3.3).
    "fee_aware_edge": True,
    # Reject an entry when the live order book has moved more than this many
    # cents past the signal's price (limit_cross pays whatever the book asks —
    # on a thin book that silently eats the whole edge). 0 = off.
    "max_entry_slippage_cents": 5,
    # Skip signals on markets with less lifetime volume than this many contracts
    # (thin books = wide spreads + adverse fills). 0 = off. Unknown volume is
    # fail-open.
    "min_market_volume": 100.0,
    # Only count tape trades younger than this many minutes for whale signals
    # and momentum clusters. Without it, a restart "discovers" hours-old whales
    # at prices that no longer exist, and 5 trades spread over 6 quiet hours
    # count as a "cluster".
    "max_trade_age_min": 15,
    "min_entry_price_cents": 15,
    "max_entry_price_cents": 85,
    # Skip any market whose resolution (close time) is more than this many days
    # out — e.g. 30 means don't take bets that won't resolve for a month+ (long-
    # dated politics markets tie up capital for months). 0 = off (no time limit).
    # Default 30: with 0, a default user's 25 open slots silently fill with
    # multi-month markets and the bot "stops trading" with capital frozen.
    "max_resolution_days": 30,
    "allowed_momentum_signal_types": ["trade_cluster"],
    "allowed_categories": None,
    "allowed_whale_categories": None,
    "allowed_momentum_categories": None,
    "contrarian_only": True,

    # "percent" = edge-scaled % of balance (below). "fixed" = a flat dollar
    # amount per trade (fixed_trade_usd), ignoring the fractions.
    "sizing_mode": "percent",
    "fixed_trade_usd": 5.0,

    "base_size_fraction": 0.03,
    "min_size_fraction": 0.02,
    "max_size_fraction": 0.06,
    "sizing_base_edge": 5.0,
    # Edge at which sizing reaches max_size_fraction. The scorer caps edge at 10
    # (whale) / 8 (momentum), so anything above 10 leaves edge-scaled sizing
    # permanently stuck near the minimum (the old default 20 was a dead knob).
    "sizing_max_edge": 10.0,
    "hard_max_position_usd": 50.0,
    "min_cash_reserve_fraction": 0.05,

    "order_style": "limit_cross",
    "cross_spread_fallback_offset": 2,
    "order_expiration_sec": 90,

    "max_open_positions": 25,
    "max_positions_per_event": 1,
    "max_daily_new_positions": 40,
    "unlimited_daily_new_positions": False,
    # 0.35, not 0.75: committing 3/4 of the bankroll by default made the
    # main engine a full-account drawdown machine for small accounts.
    "max_total_exposure_fraction": 0.35,

    "trade_scan_interval": 20,
    "position_poll_interval": 30,
    "balance_poll_interval": 60,
    "resolution_check_interval": 300,
    "whale_scan_interval": 120,
    "momentum_scan_interval": 90,
    "market_refresh_interval": 300,
    "db_cleanup_interval": 3600,

    "max_signal_age_sec": 120,

    "start_bankroll_usd": 0.0,
    "stop_loss_on_day": -50.0,
    # Daily stop-loss as a FRACTION of the day-start account total (0..1;
    # 0.05 = halt new entries once down 5% on the day). Works alongside the
    # flat-dollar stop above — whichever limit is TIGHTER binds. This is what
    # protects a $100 account (where a flat -$50 is half the bankroll) and a
    # $5000 one (where -$50 is noise) with one default. 0 = off.
    "stop_loss_on_day_pct": 0.05,
    "take_profit_on_day": 0.0,

    "trading_hours_enabled": False,
    "trading_hours_start": "00:00",
    "trading_hours_end": "23:59",
    "trading_days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    "trading_timezone_offset_min": 0,

    "min_whale_usd": 2500.0,
    "min_entry_price_frac": 0.50,

    "crypto15m_time_delay_min": 8.0,
    "crypto15m_entry_threshold": 0.70,
    # Strict threshold (hard floor): require the price actually PAID (the
    # favorite side's executable ask / the maker bid, floored) to be at or above
    # entry_threshold, and require a two-sided book. Off = legacy behaviour: the
    # threshold checks only the mid-derived favorite probability, so thin books
    # can fill below it (the "entered at 71c with an 85c threshold" complaint).
    "crypto15m_strict_threshold": True,
    "crypto15m_entry_max": 0.98,
    "crypto15m_exit_threshold": 0.40,
    # Cents BELOW the bid to price a stop-loss SELL so it sweeps depth and fills
    # in a fast drop instead of resting at the top of a falling book. 0 = at bid.
    "crypto15m_stop_slippage_cents": 0,
    # Per-bet take-profit: sell a winning position once the held side reaches this
    # price (cents). 0 = off / hold to settlement. Set it ABOVE the entry price or
    # it sells at a loss the moment a position fills.
    "crypto15m_take_profit_cents": 0,
    # Per-bet stop-loss as a FRACTION of the entry cost (stored 0..1; the UI shows
    # it as a %). Sell once a position is down >= this share of what it cost. 0 =
    # off. Works alongside the cents/price stop (crypto15m_exit_threshold) —
    # whichever triggers first exits.
    "crypto15m_stop_loss_pct": 0.0,
    # Session take-profit: once the 15m executor's realized P&L since the backend
    # started reaches $this, stop opening NEW 15m entries (open positions keep
    # being managed). 0 = off. Resets when the app restarts.
    "crypto15m_session_take_profit_usd": 0.0,
    "crypto15m_min_delta_pct": 0.0,
    # Direction-aware momentum confirmation layered ON TOP of the built-in
    # favorite gate (not the rule builder). The underlying MACD/RSI must agree
    # with the side being bought: an up-bet needs rsi>=min_rsi & macdHist>=min;
    # a down-bet needs the mirror (rsi<=100-min_rsi & macdHist<=-min). Each 0 =
    # off. Lets users widen the entry window yet only enter on strong momentum.
    "crypto15m_min_rsi": 0.0,
    "crypto15m_min_macd_hist": 0.0,
    "crypto15m_entry_diff": 0.02,
    "crypto15m_entry_style": "maker",
    "crypto15m_maker_cancel_min": 1.0,
    "crypto15m_hours_start_utc": 0,
    "crypto15m_hours_end_utc": 24,
    "crypto15m_hours": None,                  # None = use the start/end window;
                                              # a list of UTC hours (0-23) = trade
                                              # ONLY those hours (empty = never)
    "crypto15m_enabled": False,
    "crypto15m_live": False,
    "crypto15m_sizing_mode": "fixed",
    "crypto15m_order_size": 1,
    "crypto15m_balance_pct": 0.02,
    "crypto15m_max_loss_pct": 0.0,
    # Aggregate 15m risk cap: total committed 15m cost may not exceed this
    # fraction of the bankroll (0..1; 0 = off). The 7 assets' 15m windows are
    # essentially ONE correlated bet on crypto direction — without this cap the
    # only thing between a user and "70% of bankroll on one BTC candle" is the
    # per-bet size. Applied at entry: order size is trimmed to fit the budget.
    "crypto15m_max_total_pct": 0.10,
    # Down from 7: all seven assets move together, so 7 concurrent favorites is
    # one levered position, not diversification.
    "crypto15m_max_concurrent": 3,
    # Which assets the executor may open NEW positions on. None = all enabled;
    # a list of symbols restricts to those (set from the 15m tab's Trade toggles).
    "crypto15m_assets": None,
    # ── Multi-Run: parallel per-coin runners ──
    # A list of independent runner instances, each trading a DIFFERENT set of
    # coins with its OWN strategy/config, concurrently. Each runner is:
    #   {id, name, coins:[..]|null(all), mode:"paper"|"live", enabled:bool,
    #    config:{crypto15m_* overrides}}  — the overrides layer over the base
    #    crypto15m_* config so a runner only stores what it changes.
    # EMPTY/None = legacy single-engine behavior: one implicit "default" runner
    # over all coins governed by crypto15m_enabled/crypto15m_live/crypto15m_assets
    # (so existing installs and tests are unchanged). "paper" runners simulate
    # fills against live quotes (dry_run rows, zero risk) so users can race many
    # strategies to find winners before promoting one to "live".
    "crypto15m_runners": None,
    "crypto15m_poll_sec": 4,
    # "favorite" buys the market's favorite; "contrarian" fades it; "model"
    # is the SETTLEMENT SNIPER: buy the side the settlement model (CF index
    # vs strike, scaled by realized vol) calls near-certain while the quote
    # still lags — gated by the two crypto15m_model_* knobs below.
    "crypto15m_direction_mode": "favorite",
    # Sniper gates: minimum model probability for the bought side, and minimum
    # fee-adjusted edge (model prob − executable ask − taker fee, in cents).
    # Backtest on recorded ticks (132 markets): gate 0.97 within 5 min won
    # 97.7% at avg 93c → ~+3.9c/contract net of fees.
    "crypto15m_model_min_prob": 0.97,
    "crypto15m_model_min_edge_cents": 2.0,
    # Final-minute sniping (model mode ONLY): inside the last 60s the
    # settlement average is being realized print-by-print, so with >=30 of 60
    # prints in and the model >=3-sigma certain, stale quotes are the largest
    # measured edge in our recorded data (+22.8c/contract, 27/27 wins at the
    # edge>=2c gate). Every other mode keeps the hard final-minute block.
    "crypto15m_model_final_minute": True,
    # Mid-window model entries (outside the final minute). DEFAULT OFF: the
    # 2026-07-16 replay over 19,819 historical windows measured this class at
    # −0.12c/ct (t=−0.31) — no edge; the final-minute sniper is the surviving
    # mechanism. On = paper research only.
    "crypto15m_model_midwindow": False,
    # Auto-pause model-mode entries when rolling calibration (realized hit
    # rate of >=97%-confident predictions) drops below break-even. The edge
    # lives and dies on calibration holding; this is the alarm.
    "crypto15m_model_autopause": True,
    "crypto15m_record_signals": True,
    # Record whale/momentum signals while the app runs. Forced ON while
    # enable_trading is set — the engine cannot follow signals it never sees.
    "main_record_signals": True,
    # Look at 15m stops and take-profits on every price Kalshi sends (about once
    # a second), in Paper and Live alike, instead of once per pass.
    "crypto15m_fast_exits": True,
    # Paper experiment: the whale scanner downloads every public trade (about
    # 1 GB on a busy day), as Live gets them free on its socket.
    "paper_full_tape": False,

    # ── User strategy scripts (Scripts tab) ───────────────────────────
    # Scripts themselves live in the user_scripts DB table (they're code,
    # not config); these are the engine master switch and the money rails
    # that apply to EVERY script — sandboxed or trusted.
    "scripts_live_enabled": False,      # master: scripts may place orders
    "scripts_paper_mode": False,        # simulate entries as dry_run rows (paper runners' machinery)
    "script_poll_sec": 5,               # engine cadence (shares the 3s-cached snapshot)
    "script_max_entry_cents": 97,       # hard cap on any script submit price
    "script_max_contracts": 20,         # per-order size cap
    "script_max_open": 2,               # open positions per script
    "script_daily_loss_usd": 25.0,      # per-script realized daily loss → auto-disable (0 = off)
    "script_max_enabled": 10,           # concurrently enabled scripts (loop-starvation guard)

    # ── Manual terminal (Terminal tab) ────────────────────────────────
    # Rails on HAND-placed orders. They live here, not in the renderer, for
    # the same reason the script rails do: anything that spends money is
    # gated in the backend and the UI is assumed hostile. They are caps on a
    # deliberate user action, so they are set generously — the point is that
    # a mis-typed size cannot become a five-figure order, not that the user
    # needs permission to trade.
    # The two caps guard DIFFERENT mistakes, and both have to be able to bind.
    # Contracts catches a fat-fingered count (10000 for 100); notional catches
    # the money. At 100 contracts the notional cap could never fire — a
    # contract maxes out at 99c, so 100 of them is $99 — which made it dead
    # config that looked like a safety rail.
    # ── Remote control (Discord / Telegram) ───────────────────────────
    # Reading and trading are SEPARATE permissions. Turning on the bots so you
    # can check positions from a phone must not also hand a chat app the
    # ability to spend money, so remote_trading is its own switch and is off.
    "remote_discord_enabled": False,
    "remote_telegram_enabled": False,
    "remote_trading_enabled": False,     # allow buy/sell/cancel from chat
    "remote_alerts_enabled": True,       # push standing-instruction firings
    "remote_discord_user_id": "",        # the ONLY id the bot answers
    "remote_telegram_chat_id": "",       # set by the pairing handshake

    # —— AI market analysis ────────────────────
    # The API key is NOT here — it lives in the encrypted credential store
    # (ai_analyst.SECRET_NAMES), because settings.json is copied by profile
    # export and by the version-change backup, both in the clear.
    # Web search is off by default: it costs more per analysis and it sends the
    # market question to the provider's search, which is a decision the user
    # makes rather than one they discover on their bill.
    # Provider is one of ai_analyst.PROVIDERS; ollama and lmstudio run on this
    # machine and need no key. The model is one id shared by whichever
    # provider is selected; a stale one falls back to that provider's default.
    "ai_provider": "anthropic",
    "ai_model": "claude-opus-5-6",
    "ai_web_search": False,

    # —— AI agents over MCP (Cursor / Claude / Codex) ──────────────────
    # Off until switched on. Once on, the trade mode starts at PAPER: real
    # books, imaginary money. Live is a separate deliberate choice. The token
    # is in the encrypted store (mcp_server.TOKEN_SECRET), never here.
    # The caps are the AGENT's, applied on top of the terminal caps below —
    # the tighter one binds. min_edge is net of Kalshi's fee: near 50c the fee
    # alone is ~1.75c, so a 3c floor is already a thin edge.
    "mcp_enabled": False,
    "mcp_port": 47821,
    "mcp_trade_mode": "paper",           # off | paper | live
    "mcp_max_order_usd": 25.0,
    "mcp_daily_spend_usd": 100.0,
    "mcp_max_positions": 10,
    "mcp_min_edge_cents": 3.0,
    "mcp_daily_loss_usd": 50.0,          # realised today + open losses; halts agent buys
    "mcp_live_approval": True,           # live agent orders wait for the user's OK
    # The plain HTTP API (/api/v1) on the same listener, same token. Its own
    # switch, off: someone who connected Cursor did not thereby ask for an
    # endpoint any local script holding the token can drive. Same rails as MCP.
    "mcp_http_enabled": False,
    # The Brain (brain.py): agents read the shared notes and add their own.
    # On: a note is text and unlocks nothing, and a memory nobody switched on
    # is a memory nobody has. The user's switch is on the Brain panel.
    "mcp_brain": True,

    # —— Autopilot: the app runs an agent on a timer with the user's AI key ——
    # The ONE place an AI call happens without a click, so it is off, and it
    # has three budgets of its own. It uses the agent tools above with every
    # rail they carry; the key/model are the AI analysis settings.
    "autopilot_enabled": False,
    "autopilot_interval_min": 60,
    "autopilot_max_runs_per_day": 12,
    "autopilot_daily_token_budget": 1_500_000,
    "autopilot_max_steps": 15,
    "autopilot_mission": "",
    # Which of the user's named agents Autopilot runs as: its guide shapes the
    # prompt and its rules bind every order, exactly as for a connected client.
    "autopilot_agent_id": "default",
    # The user's named agents (mcp_agents.py): a guide, rules that can only
    # narrow the rails above, a paper/live mode under the global one, and a
    # token of their own in the encrypted store. None = a config from before
    # agents existed; validation turns it into the built-in Default agent.
    "mcp_agents": None,
    # What else an agent may do. Each is the USER's switch, each defaults off,
    # and none of them can be flipped by an agent (mcp_* keys are protected in
    # mcp_workbench). Live switches/risk limits is its own toggle because it is
    # the one that turns a settings edit into money moving.
    "mcp_allow_research": False,         # read collected data, history, run backtests
    "mcp_allow_scripts": False,          # write / validate / backtest / save scripts
    "mcp_allow_script_run": False,       # enable/disable the scripts IT wrote
    "mcp_allow_config": False,           # change strategy settings
    "mcp_allow_live_switches": False,    # engine on/off, live switches, risk limits

    "terminal_max_contracts": 1000,     # per manual order
    "terminal_max_notional_usd": 500.0, # per manual order, fees included

    # ── Kalshi perpetual futures. The passive research recorder + rule-builder
    # strategy engine were REMOVED 2026-07-16: the strat-hunt killed all 11
    # backtested mechanisms and every standing re-check trigger came back cold
    # on 10 days of data (fees still 5/80 bps, funding 96% exactly-zero, zero
    # stale-quote events). See python/data/research/perps-2026-07/. Only the
    # farmer below survives, as the public one-time-reward feature. ──
    "perps_ws_enabled": True,       # margin-WS quote feed for the farmer
    # ── Perps volume farmer: maker-only two-sided quoting for the in-app
    # volume rewards ($25/$50 trade; ~2-4 bps of notional at the volume
    # tiers). A volume engine with a loss budget, not a profit strategy —
    # auto-halts for the day when measured cost/volume exceeds max_cost_bps
    # (i.e. farming costs more than the bonus pays) or the loss cap. ──
    "perps_farm_enabled": False,
    "perps_farm_symbol": "KXBTCPERP",
    "perps_farm_clip_contracts": 1,          # contracts per resting quote
    "perps_farm_max_inventory_contracts": 3,  # beyond ±this, quote reduce-side only
    "perps_farm_min_spread_ticks": 2,        # stand down when book tighter than this
    "perps_farm_requote_ticks": 1,           # re-join when touch drifts > this
    "perps_farm_daily_loss_usd": 2.0,        # hard net-loss halt per UTC day
    "perps_farm_daily_volume_usd": 0.0,      # stop after this much volume (0 = off)
    "perps_farm_lifetime_volume_usd": 60.0,  # stop for good after this much ALL-TIME volume
                                             # (0 = off): the one-time reward needs $50, and
                                             # every leg past it loses ~5 bps
    "perps_farm_max_cost_bps": 4.0,          # halt when measured cost/volume$ exceeds
    "perps_farm_max_fee_bps": 0.0,           # pre-trade gate: only farm while the maker
                                             # fee we're actually charged is <= this many
                                             # bps (0 = off). Farming cost ≈ the maker fee,
                                             # so set this to the reward rate (~2 bps) and
                                             # the farmer sits idle until fees are worth it.

    # Underlying MACD/RSI on 1-min closes (detection-only rule fields).
    "crypto15m_indicator_detect": True,
    # Coinbase WebSocket spot feed (BRTI-constituent proxy — the number Kalshi
    # actually settles against). Live prices for the listed majors + the
    # final-minute settlement-average tracker that sharpens modelProb. Off =
    # REST spot chain only. Env override: KRYPT_SPOT_WS=0.
    "crypto15m_spot_ws": True,
    # Kalshi's public series of the number its crypto markets settle on
    # (kalshi_index): read about once per coin and quarter-hour, 160 KB a read,
    # to move the Coinbase price onto the index and to know the final minute.
    # Off = the coin price is Coinbase's as it comes. Never read while the
    # signed socket supplies the index itself.
    "crypto15m_index_reads": True,
    # The coin's own futures market for scripts and rules (outside_data):
    # funding, premium and open interest from Hyperliquid's public API, one
    # read a minute for all seven coins (about 20 MB a day). Off = those
    # fields are None and nothing is read.
    "crypto15m_outside_data": True,
    # Up+Down ≠ $1 arbitrage flag (market-neutral edge, detection-only).
    # Min edge 3c: both legs pay a taker fee (~2-4c round trip at mid prices),
    # so the old 1c default flagged "arbs" that lost money after fees.
    "crypto15m_arb_detect": True,
    "crypto15m_arb_min_edge_cents": 3.0,
    # Custom entry rule builder: when on, the user's {field,op,value} conditions
    # REPLACE the built-in favorite/signal gate for the 15m executor.
    "crypto15m_use_rules": False,
    "crypto15m_rules": [],
    # Directional rule mode (for imported momentum strategies, e.g. Turbine):
    # when crypto15m_rules_no is non-empty, crypto15m_rules become the YES-side
    # (buy up) conditions and crypto15m_rules_no the NO-side (buy down) — the
    # rules pick the SIDE, not just the timing. Empty = legacy behavior (rules
    # gate WHEN; side comes from crypto15m_direction_mode).
    "crypto15m_rules_no": [],

    # Pairs — temporal complement accumulation: buy YES on its dips and NO on
    # its peaks at different times in the window; every matched pair settles at
    # exactly $1, so a blended cost below the ceiling is LOCKED profit,
    # direction-agnostic. Runs alongside the directional strategy but never on
    # the same window. No stop-loss/TP by design (selling a leg un-locks the
    # margin). Off by default.
    "crypto15m_pairs_enabled": False,
    # The directional (favorite/contrarian) engine. Off = pairs-only mode: the
    # 15m tab still monitors and manages open positions, but the favorite
    # strategy opens nothing.
    "crypto15m_directional_enabled": True,
    # Max blended YES+NO cost per pair, in cents. 95 locks ≥5c gross per pair;
    # two taker fees eat ~2-4c of that, so ~1-3c net per matched pair.
    "crypto15m_pairs_ceiling_cents": 95.0,
    # A leg only buys on a DIP: its ask this many cents below its own rolling
    # median (last ~3 min of ticks).
    "crypto15m_pairs_dip_cents": 2.0,
    # Contracts per leg (the second leg always matches what the first filled).
    "crypto15m_pairs_clip": 5,
    # FIRST-leg price band. Pairs only work where the two sides genuinely
    # seesaw — near coin-flip. Below the floor the market has a strong favorite
    # and a cheap "dip" is usually the losing side trending to zero (a knife-
    # catch, not an oscillation); above the cap the complement can't fit under
    # the ceiling.
    "crypto15m_pairs_first_leg_min_cents": 35.0,
    "crypto15m_pairs_first_leg_max_cents": 60.0,

    "event_webhook_url": "",
    "stats_webhook_url": "",
    "whale_webhook_url": "",
    "momentum_webhook_url": "",
    "stats_push_interval": 3600,
    "stats_chart_window_hours": 168,
    "enable_discord": True,
}



CRYPTO15M_PRESETS: list[dict[str, Any]] = [
    {
        "id": "c15-sniper",
        "name": "Settlement Sniper",
        "tagline": "Final-minute only: strike while the settlement average is being computed.",
        "description": (
            "Unproven. Enters only inside the final 60 seconds, when >=30 of "
            "the 60 settlement prints are in, the settlement model is ~3-sigma "
            "certain, and the quote still leaves >=2c net of fees. Few trades, "
            "and one loss wipes out many wins. Paper-trade first."
        ),
        "config": {
            "crypto15m_direction_mode": "model",
            "crypto15m_model_min_prob": 0.99,
            "crypto15m_model_min_edge_cents": 2.0,
            "crypto15m_model_final_minute": True,
            "crypto15m_model_midwindow": False,
            "crypto15m_entry_style": "taker",
            "crypto15m_exit_threshold": 0.40,
            "crypto15m_indicator_detect": True,
            "crypto15m_use_rules": False,
        },
    },
    {
        "id": "c15-favorite",
        "name": "Deep Favorite",
        "tagline": "Only the deepest favorites: buy at 95-98c.",
        "description": (
            "Unproven. Buys the favorite only when it is already >=95c. One "
            "loss at 97c wipes out ~35 wins. Paper-trade first."
        ),
        "config": {
            "crypto15m_direction_mode": "favorite",
            "crypto15m_entry_threshold": 0.95,
            "crypto15m_entry_max": 0.98,
            "crypto15m_min_delta_pct": 0.0,
            "crypto15m_exit_threshold": 0.40,
            "crypto15m_entry_style": "maker",
            "crypto15m_use_rules": False,
        },
    },
    {
        "id": "c15-contrarian",
        "name": "Contrarian Fade",
        "tagline": "Fade extreme favorites — buy the cheap underdog.",
        "description": (
            "Unproven. When a side is an extreme favorite (>=90c), buys the "
            "cheap opposite side, betting the move reverts before close. Most "
            "trades lose; holds to settlement, no stop. Paper-trade first."
        ),
        "config": {
            "crypto15m_direction_mode": "contrarian",
            "crypto15m_entry_threshold": 0.90,
            "crypto15m_entry_max": 0.98,
            "crypto15m_min_delta_pct": 0.0,
            "crypto15m_exit_threshold": 0.0,
            "crypto15m_entry_style": "maker",
            "crypto15m_use_rules": False,
        },
    },
    {
        "id": "c15-momentum",
        "name": "Momentum (Δ-confirmed)",
        "tagline": "Buy the favorite only after the underlying has already moved.",
        "description": (
            "Enter the favorite only once the underlying has moved >=0.2% from "
            "the 15-minute open — a momentum filter. Unproven; paper-trade first."
        ),
        "config": {
            "crypto15m_direction_mode": "favorite",
            "crypto15m_entry_threshold": 0.80,
            "crypto15m_entry_max": 0.98,
            "crypto15m_min_delta_pct": 0.002,
            "crypto15m_exit_threshold": 0.40,
            "crypto15m_entry_style": "maker",
            "crypto15m_use_rules": False,
        },
    },
    {
        "id": "c15-fav-90-95",
        "name": "Favorite 90-95c",
        "tagline": "Favorites in the 90-95c pocket.",
        "description": (
            "Unproven. Buys favorites priced 90-95c. Paper-trade first."
        ),
        "config": {
            "crypto15m_direction_mode": "favorite",
            "crypto15m_entry_threshold": 0.90,
            "crypto15m_entry_max": 0.95,
            "crypto15m_min_delta_pct": 0.0,
            "crypto15m_exit_threshold": 0.40,
            "crypto15m_entry_style": "maker",
            "crypto15m_use_rules": False,
        },
    },
    {
        "id": "c15-macd-trend",
        "name": "MACD Trend (rules)",
        "tagline": "Enter Up when Up is favored and the underlying MACD is bullish.",
        "description": (
            "Unproven. Enters Up when Up is favored (>=55%) and the 1-minute "
            "underlying MACD histogram is positive, in the last 6 minutes. "
            "Paper-trade first."
        ),
        "config": {
            "crypto15m_direction_mode": "favorite",
            "crypto15m_entry_style": "maker",
            "crypto15m_exit_threshold": 0.40,
            "crypto15m_min_delta_pct": 0.0,
            "crypto15m_indicator_detect": True,
            "crypto15m_use_rules": True,
            "crypto15m_rules": [
                {"field": "upProb", "op": ">=", "value": 0.55},
                {"field": "macdHist", "op": ">", "value": 0.0},
                {"field": "minsLeft", "op": "<=", "value": 6.0},
            ],
        },
    },
]


def crypto15m_preset_config(preset_id: str) -> dict[str, Any] | None:
    for p in CRYPTO15M_PRESETS:
        if p["id"] == preset_id:
            return dict(p["config"])
    return None


def _camel_to_snake(name: str) -> str:
    out: list[str] = []
    for i, ch in enumerate(name):
        if ch.isupper() and i > 0:
            out.append("_")
            out.append(ch.lower())
        else:
            out.append(ch.lower() if ch.isupper() else ch)
    return "".join(out)


def _clampf(v: Any, lo: float, hi: float, default: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f:
        return default
    return max(lo, min(hi, f))


def _clampi(v: Any, lo: int, hi: int, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


_FRACTION_KEYS = [
    "base_size_fraction", "min_size_fraction", "max_size_fraction",
    "min_cash_reserve_fraction", "max_total_exposure_fraction",
]
_UNIT_KEYS = [
    "crypto15m_entry_threshold", "crypto15m_entry_max", "crypto15m_exit_threshold",
    "crypto15m_min_delta_pct", "crypto15m_entry_diff", "min_entry_price_frac",
]

# Snapshot fields a crypto15m entry rule may gate on (the rule-builder vocabulary).
# Anything not in this set is dropped by sanitize_rules so the running executor
# only ever sees rules over fields it actually computes.
_CRYPTO15M_RULE_FIELDS = [
    "favoritePrice", "entryCost", "upProb", "downProb", "deltaPct",
    "deltaSignedPct", "minsLeft", "hourUtc", "peersAgree", "marketBias",
    "arbEdgeCents", "macd", "macdSignal", "macdHist", "macdCross", "rsi",
    "settlePrints", "upAsk", "downAsk",
    "sigma1m", "modelProb", "edgeNetCents",
    # Trend / VWAP vocabulary (Turbine strategy library). The *VsVwapPct /
    # emaVsSmaPct fields are relative %s so a rule can gate on `> 0` (above) /
    # `< 0` (below); changeNmPct / velocity1mPct are momentum lookbacks in %.
    "vwap1h", "ema12", "sma20", "sma50",
    "priceVsVwapPct", "ema12VsSma20Pct", "ema1VsSma5Pct",
    "velocity1mPct", "change5mPct", "change15mPct",
]


_C15_RUNNER_MODES = ("paper", "live")


def _sanitize_runner_config(raw: Any) -> dict:
    """A Multi-Run runner stores only the crypto15m_* keys it OVERRIDES on top
    of the base config. Keep exactly those (never let a runner nest runners),
    coercing each to the type of its DEFAULT_CONFIG entry so an imported/edited
    runner can't smuggle a wrong-typed value into the sizing path."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for rk, v in raw.items():
        if not isinstance(rk, str):
            continue
        # The UI edits in camelCase (crypto15mTakeProfitCents); normalize to the
        # snake_case the runner config layers onto the base config.
        k = rk if rk.startswith("crypto15m_") else _camel_to_snake(rk)
        if not k.startswith("crypto15m_"):
            continue
        if k == "crypto15m_runners" or k not in DEFAULT_CONFIG:
            continue
        if k == "crypto15m_max_total_pct":
            # ACCOUNT-level knob only: the aggregate exposure cap guards the
            # one shared bankroll, but it was read from each runner's own cfg
            # against that shared pool — so the effective account ceiling was
            # whatever the LOOSEST active runner said, and a runner override
            # of 0 disabled the cap entirely. Runners cannot override it.
            continue
        dv = DEFAULT_CONFIG[k]
        try:
            if isinstance(dv, bool):
                out[k] = bool(v)
            elif isinstance(dv, int):
                out[k] = int(v)
            elif isinstance(dv, float):
                out[k] = float(v)
            elif isinstance(dv, str):
                out[k] = str(v)
            else:
                out[k] = v  # None-default keys (assets/hours/rules lists) pass through
        except (TypeError, ValueError):
            continue
    # Sizing-mode safety net. `crypto15m_order_size` is consumed ONLY in fixed
    # mode and `crypto15m_balance_pct` ONLY in balance_pct mode. A runner that
    # overrides one of those but NOT the mode clearly intends that sizing for
    # itself — yet the effective mode would otherwise silently inherit the BASE
    # config's mode. That is the "1 contract runner but it bought 10" bug: a
    # per-runner order_size of 1 under a balance_pct base was ignored and sized
    # by %-of-balance. Pin the mode to match the field the runner actually set.
    if "crypto15m_sizing_mode" not in out:
        if "crypto15m_order_size" in out:
            out["crypto15m_sizing_mode"] = "fixed"
        elif "crypto15m_balance_pct" in out:
            out["crypto15m_sizing_mode"] = "balance_pct"
    # Range-clamp the override with the SAME bounds the base config enforces. A
    # runner/optimizer-slot must not be able to smuggle an unclamped order_size
    # (base caps [1, 10_000]) or an out-of-range fraction into the sizing path —
    # the sizing code trusts these numbers directly. Reuse _validate_config so
    # the ranges can never drift from the base clamps; keep only the keys this
    # runner actually overrides. Terminates at one level: the inner cfg carries
    # crypto15m_runners=None, so _validate_c15_runners returns without recursing.
    if out:
        validated = _validate_config({**DEFAULT_CONFIG, **out})
        out = {k: validated[k] for k in out if k in validated}
    return out


def _validate_schedule(raw: Any) -> list | None:
    """A scheduled runner's hour→config map (Coin Optimizer output). Each slot
    is {startHour, endHour, name, config}; hours clamp to 0..24, slots with
    end<=start are dropped, config sanitized like a runner override."""
    if not isinstance(raw, list) or not raw:
        return None
    out: list[dict] = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        try:
            sh = max(0, min(24, int(s.get("startHour"))))
            eh = max(0, min(24, int(s.get("endHour"))))
        except (TypeError, ValueError):
            continue
        if eh <= sh:
            continue
        out.append({
            "startHour": sh, "endHour": eh,
            "name": (str(s.get("name") or ""))[:60],
            "config": _sanitize_runner_config(s.get("config")),
        })
    return out or None


def _validate_c15_runners(raw: Any) -> list | None:
    """Validate the Multi-Run runner list. None/empty = legacy single-engine
    mode (one implicit default runner). Drops malformed entries, dedups ids,
    restricts coins to known assets, and clamps mode to paper|live."""
    if not isinstance(raw, list) or not raw:
        return None
    try:
        from crypto15m import ALL_ASSETS as _C15_ALL
        valid_assets = {a.upper() for a in _C15_ALL}
    except Exception:
        valid_assets = {"BTC", "ETH", "SOL", "XRP", "DOGE", "HYPE", "BNB"}
    out: list[dict] = []
    seen: set[str] = set()
    for i, r in enumerate(raw):
        if not isinstance(r, dict):
            continue
        rid = (str(r.get("id") or "").strip() or f"r{i}")[:40]
        if rid in seen:
            continue
        seen.add(rid)
        coins = r.get("coins")
        if isinstance(coins, list):
            coins = [c.upper() for c in coins if isinstance(c, str) and c.upper() in valid_assets]
        else:
            coins = None  # None = all enabled assets
        mode = str(r.get("mode") or "paper").lower()
        if mode not in _C15_RUNNER_MODES:
            mode = "paper"
        out.append({
            "id": rid,
            "name": (str(r.get("name") or rid))[:60],
            "coins": coins,
            "mode": mode,
            "enabled": bool(r.get("enabled", False)),
            "config": _sanitize_runner_config(r.get("config")),
            "schedule": _validate_schedule(r.get("schedule")),
        })
    return out or None


def _validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    d = DEFAULT_CONFIG
    for k in _FRACTION_KEYS:
        cfg[k] = _clampf(cfg.get(k), 0.0, 1.0, d[k])
    for k in _UNIT_KEYS:
        cfg[k] = _clampf(cfg.get(k), 0.0, 1.0, d[k])
    if cfg["min_size_fraction"] > cfg["max_size_fraction"]:
        cfg["min_size_fraction"] = cfg["max_size_fraction"]

    if cfg.get("sizing_mode") not in ("percent", "fixed"):
        cfg["sizing_mode"] = d["sizing_mode"]
    cfg["fixed_trade_usd"] = _clampf(cfg.get("fixed_trade_usd"), 0.0, 1e9, d["fixed_trade_usd"])
    cfg["hard_max_position_usd"] = _clampf(cfg.get("hard_max_position_usd"), 0.0, 1e9, d["hard_max_position_usd"])
    cfg["min_entry_price_cents"] = _clampi(cfg.get("min_entry_price_cents"), 1, 99, d["min_entry_price_cents"])
    cfg["max_entry_price_cents"] = _clampi(cfg.get("max_entry_price_cents"), 1, 99, d["max_entry_price_cents"])
    if cfg["min_entry_price_cents"] > cfg["max_entry_price_cents"]:
        cfg["min_entry_price_cents"], cfg["max_entry_price_cents"] = (
            cfg["max_entry_price_cents"], cfg["min_entry_price_cents"],
        )
    cfg["max_open_positions"] = _clampi(cfg.get("max_open_positions"), 0, 100_000, d["max_open_positions"])
    cfg["max_resolution_days"] = _clampi(cfg.get("max_resolution_days"), 0, 100_000, d["max_resolution_days"])
    cfg["max_daily_new_positions"] = _clampi(cfg.get("max_daily_new_positions"), 0, 100_000, d["max_daily_new_positions"])
    cfg["max_positions_per_event"] = _clampi(cfg.get("max_positions_per_event"), 1, 100_000, d["max_positions_per_event"])
    # Sign-normalize instead of clamping to 0: a user typing "+50" means "stop at
    # a $50 loss" — the old clamp silently turned it into 0 = OFF while the UI
    # kept displaying 50, i.e. a safety rail that looked set but wasn't.
    cfg["stop_loss_on_day"] = -abs(_clampf(cfg.get("stop_loss_on_day"), -1e9, 1e9, d["stop_loss_on_day"]))
    cfg["stop_loss_on_day_pct"] = abs(_clampf(cfg.get("stop_loss_on_day_pct"), -1.0, 1.0, d["stop_loss_on_day_pct"]))
    cfg["take_profit_on_day"] = _clampf(cfg.get("take_profit_on_day"), 0.0, 1e9, d["take_profit_on_day"])
    cfg["fee_aware_edge"] = bool(cfg.get("fee_aware_edge", d["fee_aware_edge"]))
    cfg["max_entry_slippage_cents"] = _clampi(cfg.get("max_entry_slippage_cents"), 0, 99, d["max_entry_slippage_cents"])
    cfg["min_market_volume"] = _clampf(cfg.get("min_market_volume"), 0.0, 1e12, d["min_market_volume"])
    cfg["max_trade_age_min"] = _clampi(cfg.get("max_trade_age_min"), 1, 1440, d["max_trade_age_min"])
    cfg["auto_upgrade_api_level"] = bool(cfg.get("auto_upgrade_api_level", True))
    cfg["crypto15m_live"] = bool(cfg.get("crypto15m_live", False))
    cfg["crypto15m_order_size"] = _clampi(cfg.get("crypto15m_order_size"), 1, 10_000, d["crypto15m_order_size"])
    cfg["crypto15m_max_concurrent"] = _clampi(cfg.get("crypto15m_max_concurrent"), 1, 50, d["crypto15m_max_concurrent"])
    # crypto15m_assets: None = all enabled; a list restricts to valid symbols
    # (uppercased, unknowns dropped). Any non-list/non-None falls back to all.
    aw = cfg.get("crypto15m_assets")
    if isinstance(aw, list):
        try:
            from crypto15m import ALL_ASSETS as _C15_ALL
            valid = {a.upper() for a in _C15_ALL}
        except Exception:
            valid = {"BTC", "ETH", "SOL", "XRP", "DOGE", "HYPE", "BNB"}
        cfg["crypto15m_assets"] = [
            a.upper() for a in aw if isinstance(a, str) and a.upper() in valid
        ]
    elif aw is not None:
        cfg["crypto15m_assets"] = None
    cfg["crypto15m_runners"] = _validate_c15_runners(cfg.get("crypto15m_runners"))
    if cfg.get("crypto15m_sizing_mode") not in ("fixed", "balance_pct"):
        cfg["crypto15m_sizing_mode"] = d["crypto15m_sizing_mode"]
    cfg["crypto15m_balance_pct"] = _clampf(cfg.get("crypto15m_balance_pct"), 0.0, 1.0, d["crypto15m_balance_pct"])
    cfg["crypto15m_max_loss_pct"] = _clampf(cfg.get("crypto15m_max_loss_pct"), 0.0, 1.0, d["crypto15m_max_loss_pct"])
    cfg["crypto15m_max_total_pct"] = _clampf(cfg.get("crypto15m_max_total_pct"), 0.0, 1.0, d["crypto15m_max_total_pct"])
    cfg["crypto15m_time_delay_min"] = _clampf(cfg.get("crypto15m_time_delay_min"), 0.0, 15.0, d["crypto15m_time_delay_min"])
    if cfg.get("crypto15m_direction_mode") not in ("favorite", "contrarian", "model"):
        cfg["crypto15m_direction_mode"] = d["crypto15m_direction_mode"]
    cfg["crypto15m_model_min_prob"] = _clampf(cfg.get("crypto15m_model_min_prob"), 0.50, 1.0, d["crypto15m_model_min_prob"])
    cfg["crypto15m_model_min_edge_cents"] = _clampf(cfg.get("crypto15m_model_min_edge_cents"), 0.0, 50.0, d["crypto15m_model_min_edge_cents"])
    cfg["crypto15m_model_final_minute"] = bool(cfg.get("crypto15m_model_final_minute", d["crypto15m_model_final_minute"]))
    cfg["crypto15m_model_midwindow"] = bool(cfg.get("crypto15m_model_midwindow", d["crypto15m_model_midwindow"]))
    cfg["crypto15m_model_autopause"] = bool(cfg.get("crypto15m_model_autopause", d["crypto15m_model_autopause"]))
    cfg["crypto15m_fast_exits"] = bool(cfg.get("crypto15m_fast_exits", True))
    cfg["paper_full_tape"] = bool(cfg.get("paper_full_tape", False))
    cfg["main_record_signals"] = bool(cfg.get("main_record_signals", d["main_record_signals"]))
    if cfg.get("crypto15m_entry_style") not in ("maker", "taker"):
        cfg["crypto15m_entry_style"] = d["crypto15m_entry_style"]
    cfg["crypto15m_maker_cancel_min"] = _clampf(cfg.get("crypto15m_maker_cancel_min"), 0.0, 15.0, d["crypto15m_maker_cancel_min"])
    cfg["crypto15m_stop_slippage_cents"] = _clampi(cfg.get("crypto15m_stop_slippage_cents"), 0, 50, d["crypto15m_stop_slippage_cents"])
    cfg["crypto15m_take_profit_cents"] = _clampi(cfg.get("crypto15m_take_profit_cents"), 0, 99, d["crypto15m_take_profit_cents"])
    cfg["crypto15m_stop_loss_pct"] = _clampf(cfg.get("crypto15m_stop_loss_pct"), 0.0, 1.0, d["crypto15m_stop_loss_pct"])
    cfg["crypto15m_session_take_profit_usd"] = _clampf(cfg.get("crypto15m_session_take_profit_usd"), 0.0, 1e9, d["crypto15m_session_take_profit_usd"])
    cfg["crypto15m_min_rsi"] = _clampf(cfg.get("crypto15m_min_rsi"), 0.0, 100.0, d["crypto15m_min_rsi"])
    cfg["crypto15m_min_macd_hist"] = _clampf(cfg.get("crypto15m_min_macd_hist"), 0.0, 1e9, d["crypto15m_min_macd_hist"])
    cfg["crypto15m_hours_start_utc"] = _clampi(cfg.get("crypto15m_hours_start_utc"), 0, 24, d["crypto15m_hours_start_utc"])
    cfg["crypto15m_hours_end_utc"] = _clampi(cfg.get("crypto15m_hours_end_utc"), 0, 24, d["crypto15m_hours_end_utc"])
    # crypto15m_hours: None = fall back to the window above; a list restricts to
    # those UTC hours (0-23, deduped/sorted). Any non-list/non-None → None.
    hh = cfg.get("crypto15m_hours")
    if isinstance(hh, list):
        cfg["crypto15m_hours"] = sorted({
            int(h) for h in hh if isinstance(h, (int, float)) and 0 <= int(h) <= 23
        })
    elif hh is not None:
        cfg["crypto15m_hours"] = None
    cfg["crypto15m_indicator_detect"] = bool(cfg.get("crypto15m_indicator_detect", True))
    cfg["crypto15m_spot_ws"] = bool(cfg.get("crypto15m_spot_ws", d["crypto15m_spot_ws"]))
    cfg["crypto15m_index_reads"] = bool(cfg.get("crypto15m_index_reads", d["crypto15m_index_reads"]))
    cfg["crypto15m_outside_data"] = bool(cfg.get("crypto15m_outside_data", d["crypto15m_outside_data"]))
    cfg["crypto15m_strict_threshold"] = bool(cfg.get("crypto15m_strict_threshold", d["crypto15m_strict_threshold"]))
    cfg["crypto15m_arb_detect"] = bool(cfg.get("crypto15m_arb_detect", True))
    cfg["crypto15m_arb_min_edge_cents"] = _clampf(cfg.get("crypto15m_arb_min_edge_cents"), 0.0, 100.0, d["crypto15m_arb_min_edge_cents"])
    cfg["crypto15m_use_rules"] = bool(cfg.get("crypto15m_use_rules", False))
    cfg["crypto15m_rules"] = rules.sanitize_rules(cfg.get("crypto15m_rules"), _CRYPTO15M_RULE_FIELDS)
    cfg["crypto15m_rules_no"] = rules.sanitize_rules(cfg.get("crypto15m_rules_no"), _CRYPTO15M_RULE_FIELDS)
    # Pairs is HARD-DISABLED: live testing settled it at −$11.69 — on Kalshi's
    # single complementary book "buying the other side" is just selling the
    # first (a taker-taker scalp in disguise), and stranded first legs lose
    # nearly always. Engine code retained for research; no config can enable it.
    cfg["crypto15m_pairs_enabled"] = False
    # With pairs gone, "directional off" would mean the 15m tab does nothing —
    # the master 15m toggle is the way to turn it off.
    cfg["crypto15m_directional_enabled"] = True
    cfg["crypto15m_pairs_ceiling_cents"] = _clampf(cfg.get("crypto15m_pairs_ceiling_cents"), 50.0, 99.0, d["crypto15m_pairs_ceiling_cents"])
    cfg["crypto15m_pairs_dip_cents"] = _clampf(cfg.get("crypto15m_pairs_dip_cents"), 0.5, 30.0, d["crypto15m_pairs_dip_cents"])
    cfg["crypto15m_pairs_clip"] = _clampi(cfg.get("crypto15m_pairs_clip"), 1, 1000, d["crypto15m_pairs_clip"])
    cfg["crypto15m_pairs_first_leg_min_cents"] = _clampf(cfg.get("crypto15m_pairs_first_leg_min_cents"), 1.0, 90.0, d["crypto15m_pairs_first_leg_min_cents"])
    cfg["crypto15m_pairs_first_leg_max_cents"] = _clampf(cfg.get("crypto15m_pairs_first_leg_max_cents"), 5.0, 95.0, d["crypto15m_pairs_first_leg_max_cents"])
    if cfg["crypto15m_pairs_first_leg_min_cents"] > cfg["crypto15m_pairs_first_leg_max_cents"]:
        cfg["crypto15m_pairs_first_leg_min_cents"], cfg["crypto15m_pairs_first_leg_max_cents"] = (
            cfg["crypto15m_pairs_first_leg_max_cents"], cfg["crypto15m_pairs_first_leg_min_cents"],
        )
    # Perps farmer (recorder + strategy engine removed 2026-07-16).
    cfg["perps_ws_enabled"] = bool(cfg.get("perps_ws_enabled", d["perps_ws_enabled"]))
    cfg["perps_farm_enabled"] = bool(cfg.get("perps_farm_enabled", d["perps_farm_enabled"]))
    sym = str(cfg.get("perps_farm_symbol") or d["perps_farm_symbol"]).strip().upper().rstrip("1")
    cfg["perps_farm_symbol"] = sym if (sym.startswith("KX") and sym.endswith("PERP")) else d["perps_farm_symbol"]
    cfg["perps_farm_clip_contracts"] = _clampi(cfg.get("perps_farm_clip_contracts"), 1, 100, d["perps_farm_clip_contracts"])
    cfg["perps_farm_max_inventory_contracts"] = _clampi(cfg.get("perps_farm_max_inventory_contracts"), 1, 1000, d["perps_farm_max_inventory_contracts"])
    cfg["perps_farm_min_spread_ticks"] = _clampi(cfg.get("perps_farm_min_spread_ticks"), 1, 100, d["perps_farm_min_spread_ticks"])
    cfg["perps_farm_requote_ticks"] = _clampi(cfg.get("perps_farm_requote_ticks"), 1, 100, d["perps_farm_requote_ticks"])
    cfg["perps_farm_daily_loss_usd"] = _clampf(cfg.get("perps_farm_daily_loss_usd"), 0.1, 10000.0, d["perps_farm_daily_loss_usd"])
    cfg["perps_farm_daily_volume_usd"] = _clampf(cfg.get("perps_farm_daily_volume_usd"), 0.0, 1e9, d["perps_farm_daily_volume_usd"])
    cfg["perps_farm_lifetime_volume_usd"] = _clampf(cfg.get("perps_farm_lifetime_volume_usd"), 0.0, 1e9, d["perps_farm_lifetime_volume_usd"])
    cfg["perps_farm_max_cost_bps"] = _clampf(cfg.get("perps_farm_max_cost_bps"), 0.1, 100.0, d["perps_farm_max_cost_bps"])
    cfg["perps_farm_max_fee_bps"] = _clampf(cfg.get("perps_farm_max_fee_bps"), 0.0, 100.0, d["perps_farm_max_fee_bps"])
    # Floor the scan/poll intervals so a user can't drive them toward ~1s and get
    # rate-limited / banned by Kalshi (the UI had no minimum).
    cfg["trade_scan_interval"] = _clampi(cfg.get("trade_scan_interval"), 5, 3600, d["trade_scan_interval"])
    cfg["position_poll_interval"] = _clampi(cfg.get("position_poll_interval"), 5, 3600, d["position_poll_interval"])
    cfg["balance_poll_interval"] = _clampi(cfg.get("balance_poll_interval"), 10, 3600, d["balance_poll_interval"])
    cfg["resolution_check_interval"] = _clampi(cfg.get("resolution_check_interval"), 30, 86400, d["resolution_check_interval"])
    cfg["whale_scan_interval"] = _clampi(cfg.get("whale_scan_interval"), 30, 3600, d["whale_scan_interval"])
    cfg["momentum_scan_interval"] = _clampi(cfg.get("momentum_scan_interval"), 30, 3600, d["momentum_scan_interval"])
    cfg["market_refresh_interval"] = _clampi(cfg.get("market_refresh_interval"), 30, 86400, d["market_refresh_interval"])
    cfg["crypto15m_poll_sec"] = _clampi(cfg.get("crypto15m_poll_sec"), 2, 60, d["crypto15m_poll_sec"])
    # User-script engine: master switch + money rails (applied to every
    # script regardless of its trust mode — clamp so a mangled config can't
    # silently widen them).
    cfg["scripts_live_enabled"] = bool(cfg.get("scripts_live_enabled", False))
    cfg["scripts_paper_mode"] = bool(cfg.get("scripts_paper_mode", False))
    cfg["script_poll_sec"] = _clampi(cfg.get("script_poll_sec"), 2, 3600, d["script_poll_sec"])
    cfg["script_max_entry_cents"] = _clampi(
        cfg.get("script_max_entry_cents"), 1, 99, d["script_max_entry_cents"])
    cfg["script_max_contracts"] = _clampi(
        cfg.get("script_max_contracts"), 1, 10_000, d["script_max_contracts"])
    cfg["script_max_open"] = _clampi(cfg.get("script_max_open"), 1, 100, d["script_max_open"])
    cfg["script_daily_loss_usd"] = _clampf(
        cfg.get("script_daily_loss_usd"), 0.0, 1e6, d["script_daily_loss_usd"])
    cfg["script_max_enabled"] = _clampi(
        cfg.get("script_max_enabled"), 1, 50, d["script_max_enabled"])
    # Manual-terminal rails — clamped for the same reason as the script rails:
    # a mangled/imported config must not be able to silently widen them.
    for _k in ("remote_discord_enabled", "remote_telegram_enabled",
               "remote_trading_enabled", "remote_alerts_enabled"):
        cfg[_k] = bool(cfg.get(_k, d[_k]))
    for _k in ("remote_discord_user_id", "remote_telegram_chat_id"):
        v = cfg.get(_k, d[_k])
        # Both are numeric snowflake/chat ids; anything else is a mis-paste and
        # must not become an allowlist entry.
        v = "".join(ch for ch in str(v or "") if ch.isdigit())
        cfg[_k] = v[:32]
    # A model string from a mangled config must not travel to the provider as
    # a 404; ai_analyst.normalize_model falls it back to that provider's
    # default instead.
    import ai_analyst as _ai
    _p = str(cfg.get("ai_provider") or "").strip().lower()
    cfg["ai_provider"] = _p if _p in _ai.PROVIDERS else d["ai_provider"]
    cfg["ai_model"] = _ai.normalize_model(cfg["ai_provider"], cfg.get("ai_model"))
    cfg["ai_web_search"] = bool(cfg.get("ai_web_search", d["ai_web_search"]))
    # Agent rails: a mangled or imported config must not widen them, and an
    # unknown trade mode falls to OFF, not to the default — "paper" is safe,
    # but a typo for "live" should not quietly become anything that trades.
    cfg["mcp_enabled"] = bool(cfg.get("mcp_enabled", d["mcp_enabled"]))
    for _k in ("mcp_allow_research", "mcp_allow_scripts", "mcp_allow_script_run",
               "mcp_allow_config", "mcp_allow_live_switches", "mcp_http_enabled"):
        cfg[_k] = cfg.get(_k, d[_k]) is True
    cfg["mcp_brain"] = cfg.get("mcp_brain", True) is not False
    cfg["mcp_port"] = _clampi(cfg.get("mcp_port"), 1024, 65535, d["mcp_port"])
    _m = str(cfg.get("mcp_trade_mode") or "").strip().lower()
    cfg["mcp_trade_mode"] = _m if _m in ("off", "paper", "live") else "off"
    cfg["mcp_max_order_usd"] = _clampf(
        cfg.get("mcp_max_order_usd"), 1.0, 1e6, d["mcp_max_order_usd"])
    cfg["mcp_daily_spend_usd"] = _clampf(
        cfg.get("mcp_daily_spend_usd"), 1.0, 1e7, d["mcp_daily_spend_usd"])
    cfg["mcp_max_positions"] = _clampi(
        cfg.get("mcp_max_positions"), 1, 200, d["mcp_max_positions"])
    # Anything but an explicit False keeps approval ON: a mangled config must
    # fall toward asking, not toward silently trading.
    cfg["mcp_live_approval"] = cfg.get("mcp_live_approval", True) is not False
    cfg["autopilot_enabled"] = cfg.get("autopilot_enabled", False) is True
    cfg["autopilot_interval_min"] = _clampi(
        cfg.get("autopilot_interval_min"), 15, 1440, d["autopilot_interval_min"])
    cfg["autopilot_max_runs_per_day"] = _clampi(
        cfg.get("autopilot_max_runs_per_day"), 1, 96, d["autopilot_max_runs_per_day"])
    cfg["autopilot_daily_token_budget"] = _clampi(
        cfg.get("autopilot_daily_token_budget"), 50_000, 50_000_000,
        d["autopilot_daily_token_budget"])
    cfg["autopilot_max_steps"] = _clampi(
        cfg.get("autopilot_max_steps"), 3, 40, d["autopilot_max_steps"])
    cfg["autopilot_mission"] = str(cfg.get("autopilot_mission") or "")[:2000]
    import mcp_agents as _ag
    # After mcp_trade_mode is settled: a config with no agent list inherits
    # the global mode for its Default agent (see validate_agents).
    cfg["mcp_agents"] = _ag.validate_agents(cfg.get("mcp_agents"), cfg["mcp_trade_mode"])
    _aid = str(cfg.get("autopilot_agent_id") or "").strip().lower()
    # Not repaired to Default when the agent is gone: Autopilot refuses to run
    # as a deleted agent (autopilot.blocked_reason) rather than quietly running
    # as one with different — usually looser — rules.
    cfg["autopilot_agent_id"] = _aid if _ag.valid_id(_aid) else _ag.DEFAULT_ID
    cfg["mcp_daily_loss_usd"] = _clampf(
        cfg.get("mcp_daily_loss_usd"), 1.0, 1e6, d["mcp_daily_loss_usd"])
    cfg["mcp_min_edge_cents"] = _clampf(
        cfg.get("mcp_min_edge_cents"), 0.0, 50.0, d["mcp_min_edge_cents"])
    _am = str(cfg.get("account_mode") or "").strip().lower()
    # Only the exact word goes live. Anything else — a typo, a stale value, a
    # missing key — is paper, the side that cannot spend money.
    cfg["account_mode"] = "live" if _am == "live" else "paper"
    cfg["paper_bankroll_usd"] = _clampf(
        cfg.get("paper_bankroll_usd"), 10.0, 1e7, d["paper_bankroll_usd"])
    # Only an explicit true signs anything in Paper.
    cfg["paper_live_data"] = cfg.get("paper_live_data") is True
    cfg["shard_auto_move"] = cfg.get("shard_auto_move", True) is not False
    cfg["shard_auto_move_max_usd_day"] = _clampf(
        cfg.get("shard_auto_move_max_usd_day"), 1.0, 1e7, d["shard_auto_move_max_usd_day"])
    cfg["terminal_max_contracts"] = _clampi(
        cfg.get("terminal_max_contracts"), 1, 100_000, d["terminal_max_contracts"])
    cfg["terminal_max_notional_usd"] = _clampf(
        cfg.get("terminal_max_notional_usd"), 1.0, 1e7, d["terminal_max_notional_usd"])
    # 0/None = never expire (the UI's "0 = never" affordance was previously a
    # lie: None fell through the clamp to 90s and orders silently canceled).
    _oe = cfg.get("order_expiration_sec")
    if _oe in (None, 0, "0"):
        cfg["order_expiration_sec"] = None
    else:
        cfg["order_expiration_sec"] = _clampi(_oe, 10, 3600, d["order_expiration_sec"])
    return cfg


# Keys of features that were removed. merge_with_defaults passes unknown keys
# through, and a settings.json or saved profile written before the removal
# still carries them — so they are named and dropped here, or a stale
# `gambling_mode: true` would ride along in cfg where any later reader could
# honour it again. gambling_mode was the "Secret Strategy": it skipped every
# gate and traded each fresh signal on a random roll.
_REMOVED_KEYS = frozenset({
    "gambling_mode", "gambling_trade_probability",
    # The Kalshi environment switch (demo | production), replaced by
    # account_mode. Read once by _migrate_account_mode, then dropped.
    "kalshi_env",
    # The agents' own paper bankroll, replaced by the one paper bankroll.
    "mcp_paper_bankroll_usd",
})


def _migrate_account_mode(user: dict[str, Any]) -> dict[str, Any]:
    """A config from before account_mode existed: production -> live (an
    existing live trader keeps trading exactly as before, every per-engine
    live switch untouched); demo, or no env at all -> paper. Idempotent: a
    config that names account_mode is left alone, whatever env it also names.

    The Electron store migrates settings.json the same way on load; this is
    the backend's own copy so a config that skipped that (an old profile, a
    hand-written file) still lands on the side that cannot spend money."""
    if not isinstance(user, dict):
        return {}
    out = dict(user)
    if "account_mode" not in out and "accountMode" not in out:
        env = out.get("kalshi_env", out.get("kalshiEnv"))
        out["account_mode"] = "live" if env == "production" else "paper"
    if "paper_bankroll_usd" not in out and "paperBankrollUsd" not in out:
        old = out.get("mcp_paper_bankroll_usd", out.get("mcpPaperBankrollUsd"))
        if old is not None:
            out["paper_bankroll_usd"] = old
    return out


def account_live(cfg: dict[str, Any]) -> bool:
    """True only in Live mode. The master check every engine narrows under."""
    return str((cfg or {}).get("account_mode") or "").lower() == "live"


def scope_env(cfg: dict[str, Any]) -> str:
    """The ledger scope the account mode trades in: 'production' when Live,
    'paper' otherwise (see db.LIVE_ENV / db.PAPER_ENV)."""
    return "production" if account_live(cfg) else "paper"


def merge_with_defaults(user: dict[str, Any]) -> dict[str, Any]:
    out = dict(DEFAULT_CONFIG)
    for k, v in _migrate_account_mode(user or {}).items():
        if k in out:
            out[k] = v
            continue
        sk = _camel_to_snake(k)
        if sk in _REMOVED_KEYS:
            continue
        out[sk] = v
    return _validate_config(out)

