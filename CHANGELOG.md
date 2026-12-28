# Changelog

## 7.0.0 — 2026-12-25

Backtests and Paper now run on Kalshi's real order book and real trades, and
every result says how far off it can be. Expect lower backtest numbers than
6.5.0 showed: the old ones were too good, and this release is why we know.

### Backtests
- **Prices are recorded at Kalshi's own milliseconds**: every 15m quote, the
  top of the order book and every trade, up to 60 days.
- **Download history** on the Backtest page: 45 days of finished 15m markets
  at one price a minute, and every trade Kalshi lists for the last 7 days.
  Measured against a full record of trades, one price a minute was up to 7.8¢
  a contract off and with trades 3.8¢. A result inside that error is called
  that, not "profitable".
- **One verdict** on every backtest (15m, main bot, scripts, Coin Optimizer):
  profitable, could be luck, inside the data's error, too few trades, or
  depends on fills. AI agents get the same verdict, whole and first.
- **Orders take only the contracts that were on offer.** They fill in part,
  wait in the queue behind what was already at their price, and never buy the
  same offer twice.
- **Reality check**: replays the 15m orders your bot really sent and compares
  fill, price, exit and P&L, order by order.
- **Test my speed** (Live): five real 1¢ orders, placed and cancelled, measure
  your order delay. Backtests on recorded prices use it.
- The main bot's backtest has an account now: percent sizing, exposure cap,
  cash reserve and daily limits by the live rules.
- Fixed: scripts tested market by market could see results of the same
  quarter-hour (up to 18¢ of edge that was not there). All coins now play in
  one time-ordered stream.

### Paper
- **Fills come from the real order book.** A paper order buys the contracts
  shown, level by level at their own prices, and the rest waits at its limit.
  Stops and take-profits sell only to the buyers shown. It used to fill the
  whole order at one price.
- **When the price falls through a waiting order** it gets the contracts
  standing there plus the contracts Kalshi's trade list shows were sold under
  it. No more, no less.
- **Prices come from the order book, never from Kalshi's market list.** The
  list was about 25 seconds behind, which gave paper results 4 to 11¢ a
  contract the market never offered. Paper recordings made by 6.5.0 and older
  cannot be repaired and are never called profitable.
- **Paper | Live switch** in the top bar.
- **Coin prices closer to what Kalshi settles on.** In Paper the coin price
  is Coinbase's, and Kalshi settles on an index of several exchanges: BNB
  stood 4 basis points off it on average, XRP and HYPE 1.4. The app now reads
  Kalshi's public record of that index about once per coin each quarter-hour,
  moves Coinbase's price by the gap it measures when the gap is clear, and in
  the final minute takes the average so far from the record itself. In two
  live runs over 42 real closes, 9 in 10 prices were within 1.7 and 2.2 basis
  points of the index, from 2.8 and 3.6 before; ten seconds before a close
  the expected settlement was within 1.3 and 2.6, from 2.8 and 4.2. It helps
  the coins with a steady gap (BNB most); BTC, SOL and DOGE are about where
  they were. The model also allows for
  what is left of that distance now, so right at the strike it is less sure
  than it was: it used to call such markets at 100%. A switch on the 15m page
  turns it off; it reads only while you use the 15m prices (about 160 KB a
  read, at most 150 MB a day).

### Live trading
- 15m prices come from the live feed or the order book. If neither can be
  read, nothing new is bought on that coin for that pass; open positions are
  still managed, and the coin card says so.
- **One exit rule** for stops and take-profits everywhere. A side nobody bids
  for is judged on its lowest ask, and with nobody quoting nothing is sent (a
  real position was once rested at 0.1¢). A DOWN position with no ask can stop
  out again (its bid read as 99.9¢).
- **Fast exits**: stops and take-profits act about once a second instead of
  once a pass.
- An ask nobody made is no longer averaged into a coin's chance: a 60¢ bid
  with no seller showed as an 80% favourite.
- No new real 15m order while Kalshi's balance has not been read for 5 minutes.
- A 15m market that was sold is not bought back. The unfilled rest of a main
  bot order expires like an order that got nothing.
- Checked with real orders on a real account before release.
- A stop or take-profit that triggered and could not sell now says "triggered,
  NOT sold" with the reason, in the app and on your phone, once per reason
  instead of on every pass. Two cases used to say nothing at all.
- Kalshi's maintenance pause (Thursdays 3 to 5 AM New York) and its "this
  order already exists" answers are explained in plain words; the second is
  recorded as unconfirmed, never as rejected.
- Ready for Kalshi's renamed order and trade fields, and for its new read
  host for perps prices.
- **Fees by market.** The app used one fee for every market. Kalshi charges
  nothing on an order that waits in most markets, a quarter of the fee on one
  in the big sports, Fed and inflation markets, and nothing at all in a few.
  The ticket now shows the fee if the order trades at once and the fee if it
  waits; Paper charges a waiting order what Kalshi would (it charged the full
  fee); agents' edge checks use the market's own fee. A market whose fee
  could not be read uses the general table and says it is an estimate.
- **Parts of a contract.** Kalshi fills hundredths of a contract at tenths of
  a cent. The app read both as whole numbers: 10 at 95.7¢ was booked at 96¢,
  10 at 99.6¢ had "no price", and 0.46 of a contract was hidden from
  Positions. Prices, costs and sizes are now Kalshi's own. The app still
  sends whole contracts, never more than you hold (10.6 was read as 11, and
  the extra 0.4 would have been bought on the other outcome); a part of a
  contract is shown and settles with its market.
- **Sports games end when the game ends.** Kalshi lists a game as closing days
  after it is played, in case it runs late. The Terminal showed that date, so
  tonight's game read "2 days" and never appeared under "Ending soon". It now
  goes by the expected end; the "ends within" filter, agents' time rules, the
  AI analysis and phone quotes do too. "Ending soon" finds the games trading
  at that moment.
- The main bot books an order as unconfirmed, and looks for it, when Kalshi
  answers "already exists", "in progress" or a timeout. It used to book a
  rejection while the order could be live.
- The 15m price stop no longer sells a position that was bought at or under
  the stop price (a 30¢ longshot with a 40¢ stop was sold on the next pass).
  Picking "Contrarian fade" sets the price stop to 0.
- Perps: Kalshi writes "no seller" as a price of 922 trillion dollars. It was
  shown, and the reward farmer could have quoted from it. It is now "no
  price".

### AI agents
- **The AI Agents page is rebuilt** for someone who has never heard of MCP:
  one card with the next step, then paste one message.
- **One-click connect for 21 apps** (was 9), and a guide for any other AI
  (`llms.txt`, "Copy the guide").
- **Kip Agent is the recommended AI app** and the first on the list: Krypt's
  own app for running AI agents (krypt.cc/kip). If it is not on the computer
  the screen says where to get it. It reads the same settings as Claude Code,
  so connecting one connects the other. In Kip Agent 1.0.1 that covers your
  threads; for Kip himself and automations the card says how to bring
  krypt-trader in (Settings, Connectors, Bring in).
- **A stricter scoreboard.** "Ahead of the market" needs 100 settled events
  and three standard errors, and still says it could be luck. The legs of one
  event count once, and a forecast made while bid and ask were more than 10¢
  apart is not compared with the market (and says so).
- An agent's forecast is priced from the order book, not from Kalshi's market
  page, and its paper positions are marked from the book too.
- Forecasts and fair values keep tenths of a cent (0.1 to 99.9).
- Market search takes words in any order and shows the busiest first.
  "Closing soon" no longer misses the markets that close next.
- AI replies are no longer cut off at 4,000 tokens, and a reply that was cut
  off is an error, never a blank analysis. New models in Settings (Claude
  Opus 5.6, Sonnet 5.6, Haiku 5.5, Fable 5.2; GPT-6 line). The analyst is told
  to start from a base rate and to treat headlines as unconfirmed claims.
- Agents that change settings are told what was adjusted or ignored, and a
  wrong kind of value is refused instead of resetting your own setting.
- Cross-venue: a point-spread market is no longer paired with a win market,
  and a game listed as "A vs. B" is never priced against one team.

### Strategies
- **Strategies page**: write strategies as scripts, with ready examples to
  start from. The built-in strategies are labelled starter examples: one idea
  each, no proven edge.
- A script test uses downloaded prices when your own recordings are short,
  and says so.
- A script error names its line. Take-profit or stop set to 0 means "none".
- A test on downloaded history says when the script read trend values (RSI,
  MACD, the model): they come from another price source than the running bot.
- **A script test counts its tries.** Every different version of a script
  tested on the same data is counted, yours and your AIs' together, and the
  verdict allows for it: a profit that would not survive that many tries is
  "could be luck". Simulated with no edge at all, one of 20 versions came out
  "profitable" in 44% of runs before and 8% now.
- **Held-back data.** A script test runs on the older two thirds of the
  period. The newest third is held back for one check of a strategy you mean
  to keep, on data it was not tuned on.
- **Futures market data for strategies.** A script can now read what the
  coin's own futures market is doing, for all seven coins: the funding longs
  and shorts pay each other (Hyperliquid), and from Kraken Futures who is
  buying (taker flow over 5 and 15 minutes), how busy it is, how far the
  future stands from its index, the change in open interest, positions closed
  by force, and the share of accounts that are long. From Kalshi's own
  perpetuals, which trade on the very index these markets settle on: the
  volume and the change in open interest. For BTC, how much movement Kalshi's
  hourly price markets are pricing in (`ladderSigma1m`, in the unit of
  `sigma1m`, so a script can compare what the market expects with what the
  last minutes showed). Sixteen new values, all public and read without an
  account. **Ten of them can be backtested**: Download history now also
  fetches 45 days of them (about 4 minutes and 40 MB the first time), and
  live and the test work each one out the same way from the same numbers. The
  other six are held only by your own recordings and a test on downloaded
  history says so. The 15m cards show funding, flow, forced closes and BTC's
  expected move. One switch on the 15m page turns it all off. Be clear about
  what this is: more to test an idea on. In our own check (30 days of BTC,
  2,878 quarter-hours) none of the futures values called the next 15 minutes
  on its own; the Kalshi ones are new and were not checked that way.
- **The Brain** (new page, next to Strategies and Backtest). One saved
  memory about making strategies, shared by you and every AI you connect.
  Notes in four kinds: research, what does not work, what was learned, best
  practices. You write them on the page; a connected AI reads them before it
  writes a strategy (`get_brain`) and adds what its tests show
  (`save_brain_note`), so the next chat, or the next AI, no longer starts
  from nothing and tries the same ideas again. The page also has a **Tests**
  list the app writes by itself: every strategy test, yours or an AI's, with
  the version, the data it ran on and the verdict. An AI can change only the
  notes it wrote and cannot delete or pin; you can do all of it. A note that
  looks like it holds a key or a token is refused. A note is text: it changes
  no rule, limit or setting. On for new and existing installs; one switch on
  the page turns the AIs' access off. Everything stays on this computer.
- **Live Kalshi data in Paper** (new switch, off until you turn it on). Paper
  read Kalshi's public pages only, so it never had what a Live account has:
  the index these markets settle on every second, the live order book and
  every trade as it happens. With a Kalshi key saved, one click on the 15m
  page, in Settings or on API Keys gives Paper the same live feed, so paper
  fills, stops, recordings and the tests made from them are closer to the
  real thing. Without a key the same card walks you through adding one (the
  key is free and needs no money on Kalshi). What it does with the key is
  one thing: it opens Kalshi's data connection. No order can be sent over
  that connection, the app asks it for market data only (never your fills or
  positions), and Paper still refuses to sign any request, so nothing in
  Paper can place, change or cancel anything on your real account. No AI
  agent can switch it on, and a shared profile never carries it.
- **Kalshi's index values are recorded.** `indexAvg60Usd`, `indexAgeSec` and
  `spotVsIndexBp` were empty in every test. The app's recordings now keep
  them, so a test on your own recordings shows them exactly where live did
  (about twice a market, for half a minute). A test on downloaded history
  still has none, and says so.
- **Day of the week** for scripts: `weekdayUtc` (0 = Monday to 6 = Sunday),
  next to `hourUtc`, the same live and in every test.

### App
- **Five more languages** in Settings: German, Spanish, French, Portuguese
  and Chinese.
- A leaner look: glass on panels and buttons, plain tables and numbers, no
  background glow, one Agent Hub scene.
- Coin prices: HYPE and BNB are on the live Coinbase feed, an old trade is no
  longer shown as the current price, and a dead price source was removed.
- The Privacy page says what an AI analysis sends, and its list of hosts
  matches what the app really contacts.
- Discord and phone messages say PAPER or LIVE and use one number format.
- Win rates no longer carry a plus sign, runs that never traded do not count
  as losses, and the best and worst run are shown only when two runs traded.
- **New to Kalshi?** A button that opens Kalshi's website now asks once
  whether you have a Kalshi account. If not, it opens our sign-up link ($55
  free after your first deposit). The API Keys page also gives the link to
  copy to your phone, and the code to enter in Kalshi's app if you made your
  account in the last 72 hours without the link.
- **The AI agents video guide is remade for this version.** Every screen in
  it is the app as it is now: Connect in one click, your named agents and
  their rules, Paper, an order the rules refused with its reason, the
  results table, the Go live checklist and the Agent Hub. Same voice, same
  length (1:35).
- **Three display faults fixed.** With cash on more than one Kalshi exchange,
  "Engine online" was drawn underneath the balances in the top bar at the
  default window size; it is now a dot with the words as its tooltip until
  the window is wide enough. A switch with no label (each Multi-Run runner,
  two rows in Settings) was drawn as an empty box on a line of its own; it
  is just the switch again. The AI results table printed the engine's own
  word for a verdict ("too-few") and read "186 of 30 settled events needed";
  both are plain words now, in all languages.
- **The top bar fits every window size in Live.** With cash on three
  exchanges, "Move cash" broke onto two lines at the default window size and
  the Pause button was pushed off a window at its smallest. The per-exchange
  balances now give way first, one whole balance at a time; all of them are
  in the Move cash panel.

### From four blind test runs (a newcomer, a Kalshi user, a bot trader, an AI)
- **A new install's main bot follows nothing until you pick what.** Whale and
  momentum signals used to be on from the start, at 2 to 6% of the bankroll a
  trade; both are starter examples with no proven edge. They are off on a new
  install now. An upgrade keeps exactly what you had. The Backtest page tests
  such settings with both on, and says so, so you can look before you switch
  one on.
- **Big-trade signals no longer count combo markets.** Most of them were a
  market maker's side of a parlay at 95 to 100¢, which "won" nearly every
  time and made the Dashboard read "Whale wins 100%". Prints at 99¢ and up
  are left out too.
- The Dashboard says what else is running when the main bot is paused, and
  shows what 15-minute crypto and your strategies have open, won and lost.
- **Stop all** is always in the top bar, and says that open positions and
  resting orders stay. Start and Pause say what they did.
- "Why is it not trading" reads in plain words ("edge after fees was -3.1,
  your minimum is 5"), and an idle bot is no longer shown in red.
- A backtest that lost money inside the data's error now says "Lost money in
  this test, but too close to call". The page scrolls to a new result.
- The 15-minute cards show the strike and the distance to it, not the app's
  own first price. "Model calibration" says when it has no data yet.
- In Paper the 15-minute page says Paper, not "Monitor only".
- "Make one with AI" refuses a reply with no code in it, and says these
  strategies trade the 15-minute crypto markets.
- Checking the held-back data asks first: only the first look is a clean one.
- Money rounds to the cent before it is shown (no more "-$0.00").
- AI agents: `discover_markets` filters by time left, volume and category;
  `list_scripts` shows what each script's orders did; `get_status` names the
  switches that are off and where they are; a Polymarket market with a
  different name ("New England" for "England") is no longer a match; a
  script saved under an invented id is refused.
- The sandbox's import error no longer suggests Trusted mode without saying
  what it switches off.
- **Search finds plain words.** "temperature", "nasdaq", "weather",
  "basketball" and "inflation" found nothing or the wrong markets: the search
  only knew ticker names. It now also looks under the subject Kalshi files a
  series under, and when nothing matches it names the word that failed.
- AI agents: a new tool, `get_crypto_markets`, gives the live 15-minute
  markets with coin price, strike, model and futures values (an agent asked
  to forecast one had only the market's page). The long "how to read this"
  text comes with an agent's first backtest answer and a short form after
  it. Switching on a script that no test of that exact version ever traded
  says so. `get_price_history` says when it gave less than was asked for.
- A warning that points to Settings opens Settings on the tab that holds the
  switch.

## 6.5.0 — 2026-12-02

Perps get a real page, every AI app connects in one click, and Stop all
stops all — including the paths that could quietly turn things back on.

### Perps
- **Market browser** on the Perps page: every Kalshi perps market (stocks,
  crypto, metals, indices, energy — about 143 today) with last, bid/ask,
  index, basis, last funding, 24h volume, open interest and leverage. Public
  data, so it works in **Paper**. A market with no price shows a dash, never
  $0. No trade buttons.
- **Positions & risk** (Live): Kalshi's own estimated liquidation price,
  how far you are from it, margin, leverage, unrealized P&L and 30 days of
  funding. Positions within 5% of liquidation are flagged.
- **The volume farmer stops in time.** It stops for good after $60 of total
  volume (the signup reward is one-time; every trade past it costs fees), and
  halts for the day if Kalshi liquidates any perps position.
- **Maintenance window fixed for winter.** It follows New York time now; the
  old window ended 50 minutes early from November to March.
- **Switching to Paper pulls the farmer's live quotes first.** They used to
  stay on Kalshi's book with nothing managing them.

### AI agents
- **One-click connect for 9 apps:** Claude Code, Cursor, Claude Desktop,
  Codex, ChatGPT desktop, Windsurf, Gemini CLI, VS Code (Copilot) and
  OpenCode. The app writes the entry into that app's config with a dated
  backup, keeps everything else, and leaves a file it can't read alone.
- **New tools that save turns:** record several forecasts at once, close a
  position, cancel all of an agent's own orders, cross-venue comparison and
  price history — each through the same checks as the one-at-a-time tools.
- **An agent can still withdraw its own live orders after Stop all** (in a
  Live account). Nothing else unlocks: no buys, no sells.
- Unsure Polymarket matches are no longer priced for agents; a batch of
  wrong tickers no longer slows the whole app's market data; a failed read
  says why.

### Stop all, and the money between Kalshi's exchanges
- **Stop all** says so when the engine didn't confirm it, instead of
  "Stopped" over a backend still trading, and it also takes away an agent's
  permission to switch engines back on.
- **Moving collateral between Kalshi's exchanges:** a second order no longer
  counts money the first already spent; a transfer that timed out counts
  against the daily cap and isn't repeated; a slow Kalshi can't hold every
  order up; agents get at most half the daily cap. A switch to Paper while
  money is moving refuses the order cleanly (nothing was sent).
- **Cancels reach the right exchange** even when the order's market has to
  be looked up.
- Manual trades get a random signal id, not one derived from the clock.

### Other
- The Kalshi sign-up link is a single link, and it now gives **$55** after
  your first deposit (was $25).

## 6.4.0 — 2026-10-07

The AI agents release. Your own AI (MCP, HTTP API or in-app Autopilot) is the
front door: it researches, forecasts and trades, and a scoreboard says whether
it beats the price before it touches real money. **Paper** replaces Kalshi demo:
production's real books, imaginary money, no Kalshi account needed. Build your
own named agents and watch them in the Agent Hub. 6.0.0 was never published as
a build, so this is the first v6 release and the 6.0.0 notes below ship in it.

### Paper replaces Kalshi's demo exchange
- **Kalshi demo is gone from the app.** Its markets weren't production's, its
  books were thin, and new demo accounts barely worked. No demo host, key slot,
  link or wording remains; keys come from kalshi.com only.
- **One app-wide account mode: Paper | Live.** Paper (the default) trades
  Kalshi production's real markets and order books with an imaginary bankroll
  you choose, and it is the master switch: the bot, 15-minute crypto (every
  Multi-Run runner), scripts, the Terminal ticket, phone orders, standing
  rules, AI agents and Autopilot all trade the paper book, and nothing can send
  a real order. Each engine's own live switch still applies — it can only
  narrow Live, never widen Paper. A decision is pinned to the mode it was made
  in, so a Paper ↔ Live switch mid-flight is refused before anything is routed
  or signed.
- **No Kalshi account needed for Paper.** Market data comes from Kalshi's
  public endpoints, unsigned; in Paper the app signs nothing (not even the
  websocket — prices fall back to REST, labelled as such). Onboarding offers
  **Start on paper**; adding a key is the step before going live.
- **Paper fills are honest.** An order fills at once against the real book,
  level by level, with Kalshi's fee; the rest rests and fills only if the real
  book later crosses the limit — at the limit, never on a print at its price
  (queue position is unknowable), and never twice from the same visible
  depth. Sells beyond what you hold and buys beyond your free paper cash are
  refused. Positions settle on the real outcome. (An AI agent's order in its
  own paper trade mode is immediate-or-cancel: it takes what is offered up to
  its limit and the rest is dropped.)
- **One paper balance** with a starting amount (it applies at the next Reset,
  never to a book already running) and **Reset** (Settings → Account,
  confirmed in-app). Dashboard, My Book, Positions and History show the paper
  book in Paper, under a **PAPER** pill. Paper and live rows never mix in any
  view, cap or ownership rule.
- **Go live** (Settings → Account) verifies your key on a click, names every
  engine that would start spending, and needs an explicit tick. **Paper** is
  one click back; its confirm says that Paper also pauses the exits managing
  any real positions, which stay open on Kalshi. Agents cannot switch the mode
  or refill the paper bankroll, and the mode never travels in a profile.
- **Upgrading:** a profile that was on demo opens in Paper. A profile that was
  on production opens **Live**, with every engine switch exactly as it was —
  an existing live trader's app does not change behaviour. Old demo keys stay
  on disk but are never used; old demo history stays in the database, shown
  under History → Book → "Kalshi demo (retired)" and counted nowhere.

### AI agents over MCP and HTTP
- **Connect Cursor, Claude Code, Claude Desktop or Codex** to a loopback MCP
  server inside the app (AI Agents page). One click copies a ready config for
  each client; the token goes backend → main → clipboard and is never shown on
  screen. Claude Code configs use `--scope user` (the default scope only loads
  in the folder the command was run from); Codex connects over HTTP directly
  (`http_headers`); Claude Desktop goes through the stdio bridge.
- **A plain HTTP API** (`/api/v1`: list tools, call a tool, an OpenAPI spec)
  for scripts, n8n, LangChain or anything else that doesn't speak MCP. It is a
  second door on the same listener with the same Host/Origin/token checks, and
  every call goes through the same dispatcher as MCP, so it has no rail of its
  own to drift. Refusals are JSON in the MCP's own words. Off until its own
  switch; the copy button gives curl and Python examples.
- **Trade mode: off, paper or live.** Paper fills against the REAL order book
  with imaginary money and settles on the real outcome — a synthetic book would
  teach an agent to trade the simulator. Live is its own confirmed switch, runs
  through the desktop ticket's submit path, and only means real money while
  the app is Live; in Paper it narrows to paper.
- **No buy without a forecast, no forecast without an edge.** An agent must
  record its fair value first, and the order is refused unless it beats the
  price by your minimum edge after Kalshi's fee. Agent caps (per order, per
  day, open positions) stack on the terminal's; an agent can only sell or
  cancel what its own buys filled; every attempt, refused or not, is logged.
- **Ask me first** (on by default): a live agent order waits for your approval
  in the app or by phone (`agents`, `approve N`, `reject N`). It is re-checked
  against the market at the moment you approve, counts against the daily spend
  cap while it waits, and expires after 10 minutes.
- **Daily loss stop**: realised losses today plus open losses at the bid. At
  the limit, agent buys stop for the UTC day; selling to exit never does.
- **Workbench, each behind its own toggle, all off by default.** *Research:*
  collected 15m signals/ticks, whale trades, momentum alerts and trade
  history; bucketed win rates (gross edge vs price paid, said as gross); the
  Backtest page's own backtesters with a hypothetical config change.
  *Strategy scripts:* the script guide, validate, backtest, save — always
  sandboxed and always saved disabled; a separate toggle lets an agent switch
  on the scripts it wrote, and the Scripts page still decides paper vs live.
  *Settings:* strategy settings, and — a separate, confirmed toggle — engine
  on/off, live switches and risk limits. Every config key is classified; the
  account mode and paper bankroll, credentials, trusted scripts and the
  agent's own permissions and caps are never changeable by an agent.

### AI agents are the front door
- **New installs open on AI Agents**, and the sidebar leads with an AGENTS
  group (AI Agents, Agent Hub) above Manual and Automation. A returning user
  opens where they left off.
- **Onboarding: "Connect your AI agent".** Pick Claude Code, Cursor, Claude
  Desktop or Codex, copy its config, and a live line turns green the moment
  that client connects or calls. From off, copying switches the agent server
  on with trading set to **paper** — onboarding can never turn on live. If
  your agents are already LIVE it says so and leaves the mode alone, and with
  the agent server off it asks before switching it back on, because under live
  that is what lets an agent place real orders. "In-app Autopilot" opens the
  Autopilot quickstart as its own step. Then **Paper or Live**: "Start on paper
  (no Kalshi account needed)" or add a key. The agent and key steps are
  skippable.
- **The AI Agents page leads with the loop**: connect → watch it research (its
  real tool calls, live) → it trades on paper → the scoreboard says whether it
  beats the market, per agent.
- **Connections panel** (AI Agents): one row per connection — Kalshi, AI keys,
  MCP, HTTP API, Autopilot, Discord/Telegram, the price feed — each with a fix
  and a link or copy action. Opening it checks local state only; network checks (a
  signed Kalshi read, your AI provider's key check, a loopback HTTP call) run
  only on **Run checks**.

### Build your own AI traders
- **Named agents on the AI Agents page ("Your agents").** Each is your own
  trader: a name, emoji and colour, a **guide** in your words (how it should
  think and decide), **decision rules** (categories it may / may never trade,
  an entry-price band, time to close, YES/NO/both, max contracts per market,
  max open positions, a minimum edge) and **its own money caps** (per order,
  per day), plus a paper/live mode. Up to 12. Start from five honest
  templates (Careful Researcher, Sports Value, Crypto 15m Forecaster,
  Contrarian, Closing-Soon Grinder) or blank; duplicate, export / import
  (no token, no id, no mode: an import arrives on paper), switch off, delete.
- **Every agent has its own token.** The token a request carries decides
  which agent it is, on MCP, the stdio bridge and the HTTP API. The original
  token is the built-in **Default** agent's, so every client config copied
  before this keeps working, unchanged. Connect copies that agent's config
  (backend → main → clipboard) under its own server name, so two agents can
  sit side by side in one client. Rotate per agent; deleting or switching off
  an agent refuses its token at once.
- **Rules only narrow.** Every rule is enforced in the backend on every buy,
  with refusals that name the agent ("Sports Sam's rules: only Sports
  markets"; "…entry at 85¢ is above Sports Sam's 80¢ max"; "…closes in 6.0
  days; Sports Sam trades ≤48h to close"). An agent's minimum edge below the
  global one, or caps above the global ones, change nothing; the global caps
  still bind all agents together. The guide is text for the model and
  unlocks nothing. Exits are never blocked by a rule.
- **Ownership is per agent.** An agent may sell or cancel only what IT
  opened (live by fills, per account mode; paper positions are kept per
  agent), and a buy must cite a forecast that agent recorded. Legacy orders,
  paper fills and forecasts belong to Default (idempotent migration).
  Strategy scripts an agent writes are tagged with that agent: another agent
  can neither edit nor switch them, and a forecast-only agent (max positions
  or contracts 0) writes no scripts and changes no engine settings.
- **Tokens survive restarts and resets of the wrong kind.** A token file is
  deleted only when an agent present in the previous config main sent is
  gone from the next one — never because the backend started on defaults or
  main fell back to defaults on an unreadable settings.json. An unreadable
  token is never "replaced" by a new one on Connect.
- **The global trade mode stays the master:** off ⇒ nobody trades, paper ⇒
  everybody paper, live ⇒ only agents set to live; the rest keep trading
  paper. And all of it is paper while the app is in Paper.
- **Personality is delivered:** MCP `initialize` instructions carry "You are
  <name>", the guide and a plain summary of the hard rules (Default, unchanged,
  keeps the instructions it always had), and a `get_my_agent` tool returns the
  same. **Autopilot** has "Run as agent" (panel and quickstart): its prompt
  carries that agent's guide and rules, every order is held to them, and it
  refuses to run as a deleted or switched-off agent.
- **Records per agent:** the scoreboard has a per-agent breakdown
  (forecasts, settled, skill, verdict), paper P&L per agent, live orders per
  agent; the activity table, approvals (in the app and the phone's
  "approve N" text) and the tool-call stream name the agent (its name cleaned
  and capped like every other stream field). The live status counts agents as
  live only when the global mode is live AND an enabled agent is set to live,
  and lists them.

### Go live for agents: one checklist
- **Go live** on the AI Agents page puts everything that decides whether an
  agent can spend real money on one screen, each item with its real state and
  fixable there: the Kalshi key (saved, and verified only when you click
  Verify), your agents' record, **which agents go live** (a tick per enabled
  agent with its own record; never every agent by default), caps (with a "Use
  starter caps" preset of $5/order, $20/day, 3 positions, $10 daily loss),
  approvals (on by default; turning them off needs its own red confirm), and
  the account mode — if the app is still in Paper, the same list of armed
  engines the account's Go live confirms with.
- **The record is information, not a gate**, and it is never softened. "Not
  enough settled forecasts yet", "So far it does NOT beat the market price" and
  "So far it beats the market (n=…)" come from the scoreboard's own thresholds
  (30 settled markets; two standard errors), read from the agents' rows and not
  the Analyse button's. Anything short of a real win, or a losing paper book,
  needs an explicit tick-box before Go live unlocks.
- **One write.** The final button sends a single `config.update` holding the
  account mode (only if it must change), `mcpTradeMode: 'live'`, the caps that
  changed, the approval switch, and each agent's mode — ticked ones live,
  every other one paper, so the agents that can spend afterwards are exactly
  the ones the summary named. It never writes the MCP server, Autopilot,
  permissions, any agent's rules or any other engine. **Back to paper**
  changes agent trade mode only and leaves the account mode alone.
- **A red "LIVE: agents can spend real money" bar** sits at the top of AI
  Agents while the app is Live and an enabled agent is set to live. It reads
  the same arm as the sidebar status and has a one-click Back to paper.
- Pure logic in `src/utils/goLive.ts`, pinned by `test/goLive.test.ts`.

### Kalshi keys a beginner can add
- **Ed25519 Kalshi keys work.** Kalshi's key page now creates Ed25519 by
  default; the app accepted RSA only, so a beginner who kept the default got
  "not an RSA private key" for a good key. Both sign exactly as Kalshi
  documents (Ed25519 over the message; RSA-PSS/SHA-256). The API Keys page
  shows which type is saved.
- **Kalshi key wizard** (onboarding's "add my key", API Keys, and Go live):
  open Kalshi's API key page on kalshi.com, paste the Key ID, then
  drop, pick or paste the key file. Read in the window as text — no file path
  ever crosses to the backend. Every screen has Back and "I'll do this later".
  Saving a key never switches the app to Live; in Paper the result says so.
- **Paste mistakes are named before saving**, by a shared checker
  (`shared/kalshiKeys.ts`) that main runs AGAIN on `credentials:save`: Key ID
  not UUID-shaped, a public key, a password-protected key, missing BEGIN/END
  lines (repaired when the body alone is a valid key), mangled line breaks,
  CRLF and `\n` escapes (repaired), quotes and stray whitespace (repaired),
  the Key ID and key swapped, an EC/OpenSSH key, a truncated or altered
  body, two keys in one paste, an AI key in the Key ID box.
- **Saving tests at once, and a failure says what to do**
  (`verifyCredentials`, `python/kalshi_key_check.py`): unknown Key ID,
  malformed Key ID, mismatched key pair, computer clock off, key refused,
  rate limited, Kalshi down, network down — each from what Kalshi actually
  sends. The plain Test button gets the same sentences. Success reads
  "Connected to Kalshi · balance $X", with a warning to fund at least $25
  before trading Live (below that most orders fall under Kalshi's $1 minimum).
  The signed read runs on your click, and works in Paper without switching
  the app.
- The Kalshi key id is registered with the log scrubber as soon as it is
  saved, not at the next trader-loop restart.

### Autopilot
- The app can run an agent on a schedule with your own AI key or local model —
  the same tools and rails as a connected client, nothing more. Off by
  default, with three budgets checked before every call: runs per day, tokens
  per day, tool calls per run. Every run is logged with its tokens, cost (where
  the provider publishes prices), each tool it called and its own report. A
  model that can't call tools is refused before a run is recorded, and a turn
  with no usage block (local servers) is counted as an estimate, never as zero.
- **Quickstart** (Autopilot panel, AI Agents' "In-app Autopilot", and
  onboarding): provider (with official "get a key" / download links) → key or
  local server, tested → mission → budget → on, in paper → Run now. Four
  mission templates written to the rails (forecast first, edge after fees).
  Light / Standard / Heavy budgets with "at most about $X a day" where a price
  is published, "free" for local, and no guessed number otherwise. Nothing is
  written until the last screen, in one `config.update` that can only say
  paper — it switches agent trading from off OR live to paper, and says so
  first.

### AI analysis, on your own key or your own machine
- **Analyse** on any market page gives a fair value and an argument. It runs
  only on a click (every call is billed to you), has no trade button, renders
  absent fields to the model as `--` with "not zero" said in words, and turns
  a fair value outside 1–99 into no number and an `unclear` verdict.
- **Six providers:** Anthropic and OpenAI, OpenRouter and Google Gemini (your
  own key), or Ollama and LM Studio on your own machine (no key, no bill).
  Each is written to its provider — where the system prompt goes, how web
  search is declared, what a citation looks like, and which failure means
  "your key is wrong" vs "start the server" — while every reply goes through
  the same parser. Ollama's context window is set and an overflow refused,
  because Ollama silently drops the FRONT of an overflowing prompt, system
  prompt included. Hosts are fixed in the app, local ones on `127.0.0.1`.
- **Test connection** uses free endpoints (model listings) only, never a
  billed completion. Keys live in the encrypted credential store, never in
  `settings.json`, and are registered with the log scrubber; the Gemini key
  travels in a header, never a URL.

### Forecast scoreboard
- Every AI fair value — from the Analyse button and from agents — is scored
  against the market price at the moment it was made, once the market settles.
  Brier score, paired; one forecast per market; no verdict under 30 settled
  markets or inside two standard errors.
- Each forecaster is scored on its own calls: the agent's client is kept
  apart from its model, and two named agents on the same client and model are
  two records, here and on the AI Agents page.

### Agent Hub (was Live Visualizer)
- **Three live scenes**, switchable from the page: *Spaceship* (a crew carries
  each signal, order and win from room to room), *The Council* (trading
  personas argue every signal; the gavel delivers what the bot actually did)
  and *Orbital* (signals arrive as comets, trades orbit on their price lane,
  settlements go nova or fall into the losses well). Fullscreen and Tour /
  Cinematic camera. three.js loads only when the page opens, in its own
  chunks, so startup is unchanged.
- **Walk it in first person.** *Walk* (Spaceship and Council) drops you into
  the scene at eye height: WASD to move, the mouse (or ← / →, for a steady
  pan) to look, Shift to run, the wheel to zoom the lens. Walk out
  through an **EXIT door** — the stern door on the ship slides open as you
  come, the Council's vault door spins its wheel — or press Esc, and the
  camera goes back to the overview. On foot the ship is a ship: full-height
  walls with big windows (you still see the crew next door, and space through
  the hull), headers over the doorways and a lit roof — none of which the
  isometric view draws, so it is unchanged. The crew keep working around you,
  whoever is speaking at the Council turns to look at you, and the bunker
  gets its fourth wall. Works in Fullscreen, for recording.
- **Talk to the crew.** Everyone aboard the Spaceship is somebody now — Ada
  Vantablack who keeps the noise in a jar, Bo the Unquenched and his ember
  Gerald, Tess who writes each order a goodbye note, Rex who makes you sign a
  verbal waiver, Captain Mossy (magnificent) and the rest, thirteen crew and a
  captain. Walk up to one, press **E**, and talk: they stop what they're
  doing and turn to you, the answers type out, you pick what to say (1–9, the
  arrows, or click). They mutter as you pass, too. They talk about their jobs
  and themselves and never about your money: no crew line carries a number.
- **Read-only, and it costs nothing.** No scene can place an order, change a
  setting or start a job. The extra reads are the saved backtest results
  (never a re-run), Autopilot's status for the Spaceship's bridge (local only,
  every 20 s while the page is open) and the scoreboard for the Council.
- **Your agents, as themselves.** Every agent tool call is pushed to the app
  (`mcp:toolCall`) from the one dispatcher every caller uses — MCP clients, the
  stdio bridge, the HTTP API and Autopilot — carrying only whitelisted fields
  (client, agent, tool, ok/refused, a ticker or forecast number, duration);
  nothing an agent typed is forwarded raw, everything credential-shaped is
  dropped (case-folded, fragments included), and a looping agent is throttled
  (the next event says how many calls it skipped). On the Spaceship an agent
  comes aboard on its first real call as its own crew member — a named agent
  with its name and emoji on the tag and its colour on the suit — and walks to
  the room of what that call did: research for market reads, the bridge for
  forecasts, the backtest chamber, the forge for scripts and settings, the
  desk for paper/live orders (always labelled); it runs to Risk when a rail
  refuses, quoting the reason. One agent driven from two clients is one crew
  member, and an agent that never called never boards.
- **The Council of real forecasters.** With two or more (agents that called
  `record_forecast`, and the Analyse button), the seats are theirs: each
  quotes only its own fair value on the market and the mid it argued against,
  a seat with no call shows "—", a named agent sits in its own name and colour
  with a few words of its guide (never a phrase with a digit in it), and WHO
  CALLED IT? shows each one's real Brier and skill vs the market. The personas
  remain under two forecasters and behind a "Personas | Your agents" toggle,
  and score each persona's own rule against real settlements.
- **Every room shows something that really happened, and idles when nothing
  did.** An in-app activity feed (memory only, sends nothing anywhere) carries
  what you and your agents just did into the Spaceship:
  - *Research Lab*: bot signals and AI analyses ("Claude: Fed cut · fair 58¢ ·
    cheap"). A traded signal goes to the desk; any other is "skipped".
  - *Strategy Forge*: script saves, validations, enables and engine
    auto-disables, applied strategies and profiles, agent script and settings
    edits.
  - *Backtest Chamber*: a backtest finishing anywhere in the app plays back its
    real equity curve with its real numbers ("15m · Sniper · 30d · 412 trades ·
    +1.6¢/ct ✓"). Between runs it shows the last saved results as a still.
  - *Optimizer*: a Coin Optimizer run's result, and a scheduled runner
    switching strategy at the top of the UTC hour ("14:00 UTC BTC → Sniper").
  - *Trading Desk*: bot, script, manual and AI-agent orders, each labelled;
    paper agent orders never fly to Kalshi.
  - *Vault / Risk*: settlements, standing rules firing, the daily stop.
  - *Bridge*: agent approval requests and answers, Autopilot runs.
  - *The Council*: the Quant quotes a real AI read on the very market being
    debated; *Orbital* logs manual and agent orders.
  Open the hub after running a backtest elsewhere and it replays the last
  three minutes as quick beats. With nothing happening the crew wander and
  work their stations and say nothing — no timer re-"runs" saved backtests,
  cycles saved schedules, forges a fake strategy chip or makes the captain
  chat.
- **Only real numbers.** A win rate with no settled trades, a session P&L with
  no baseline, a backtest nobody ran: all shown as a dash, never a zero or a
  made-up verdict. With no keys and no signals the scenes idle.
- **PAYDAY is earned.** The celebration fires on a real settlement of at least
  $25 (or 2% of your balance, if that's more), or when the session P&L reaches
  a new +$100 step — with the real amount, at most once a minute. The Wins /
  Losses pots count this session's settlements only, once each.

### App tour and Replay onboarding
- **A spotlight tour of the app.** It dims the window, rings each sidebar
  tab in sidebar order (AI Agents through About), then the wallet card,
  the armed-engine status, Start/Pause trading and the info button.
  Each stop is a glass card with one or two plain sentences on what the tab
  is for, a step count, Back / Next / Skip tour, and "Go there" for tabs.
  Arrow keys and Enter move, Esc closes, focus stays in the card and goes
  back where it was. The card flips side so it never leaves the screen and
  stays clear of the title bar (a window drag region that would swallow its
  clicks); a tab that isn't on screen (a folded group) is skipped. One
  box-shadow does the dimming and the cutout, nothing runs per frame, and
  reduced motion drops the transitions. No new dependency.
- **An ⓘ button next to AUTH OK / AUTH NEEDED** starts the tour. After the
  first onboarding only, a one-time "Take a 1-minute tour of the app?" prompt
  (Start / Not now); the tour never starts by itself.
- **Settings → App preferences → Getting started: Replay onboarding** (and
  Take the tour). A replay is UI state: it resets nothing (disclaimer,
  settings, keys, profiles, the page you were on), can be closed at any
  step, shows the disclaimer as already accepted and read-only, and writes
  only what you explicitly do in a step, as on first run.
- **Onboarding opens once after this update** for everyone upgrading.
  It used to open only while the disclaimer was unaccepted, so nobody coming
  from 6.0 ever saw the new setup. It comes up as a replay marked "New in this
  version": closable at any step, the disclaimer shown as already accepted,
  nothing written unless you act in a step, and you stay on your page. Closing
  or finishing it records it as seen, and then the one-time tour offer
  follows. A future version can bring it back by raising
  `ONBOARDING_REVISION` (`shared/onboarding.ts`).
- **Onboarding's Continue button was cut off in a smaller window.** The panel's
  layout class lost to the glass panel's inline `display`, so the middle never
  scrolled. Fullscreen had room for everything; a normal window clipped the
  footer.
- Tests pin every tour stop to a target the Sidebar, TopBar and TitleBar
  render (stable `data-tour` ids), derive the stop order from the Sidebar's
  nav (a new tab without a stop fails), and cover the replay writing nothing
  and the prompt showing once.
- **A video guide to AI agents** (1:35, voiced, captions burned in). Mossy
  walks through connecting an agent, naming agents and their rules, paper
  first, the forecast-and-edge rule every buy has to pass, the scoreboard,
  going live with approvals, and the Agent Hub, on real screens from the app.
  It's on the onboarding welcome step and behind **Video guide** on the AI Agents
  page. It ships inside the app (about 10 MB) and plays offline; nothing is
  fetched.

### Removed: built-in strategy presets and the Secret Strategy
- **The preset cards are gone from Strategies** (Edge Stack, Sports Momentum,
  Crypto Whale), along with their ranking and backtested-edge chips. Those
  chips came from a small in-sample history; the later 13.7k-signal audit
  measured the whale leg net-negative after fees and the momentum leg at zero,
  and a ranked card with a green number is what a new user sizes money off.
  The page now holds only strategies you or your AI made: save the current
  settings, apply, rename, update, export, delete, and a new Import (which
  adds without applying). An empty page explains the three ways to make one:
  tune Settings and save, write a script on Scripts, or let an agent with
  "Change strategy settings" on tune it. The machinery went with them:
  `electron/system/strategies.ts`, the `config:listStrategies` /
  `config:applyStrategy` IPC, the preset branch of `profiles:apply`,
  `StrategyPreset`, and the unused Python mirror (`STRATEGY_PRESETS`,
  `strategy_full_config`). The 15m crypto presets are a different feature and
  stay.
- **The Secret Strategy (gambling mode) is gone.** It skipped every trading
  gate and traded each fresh signal on a 10% random roll. The engine path in
  `trader.py`, the `gambling_mode` / `gambling_trade_probability` config keys
  (and their agent classification), and the Agent Hub roulette wheel are
  removed.
- **Migration.** Old `settings.json` files and saved profiles load cleanly
  (`electron/system/legacy-settings.ts`, pinned by `test/legacySettings.test.ts`):
  - an `activeProfileId` naming a removed preset becomes "none";
  - `gamblingMode` / `gamblingTradeProbability` are dropped on load, on
    profile import, and from any patch or replace. Where `gamblingMode` was
    on, the gates the Secret Strategy threw open (confidence 0, edge -1000,
    entry 1..99c, contrarian off) are raised back to at least the defaults,
    since dropping only the flag would have turned a 10% coin flip into
    "trade every signal". A running config that had it on is also disarmed
    (auto-trading off), so re-arming is your call. The backend drops both
    keys too (`merge_with_defaults`), and a test pins that a cfg still saying
    `gambling_mode: True` trades exactly like one without it.
  - A config left by a removed preset otherwise keeps running as it was.
    Edge Stack's hidden per-source category lists (`allowedWhaleCategories`,
    `allowedMomentumCategories`) stay in force and stay named by the
    Dashboard warning; re-picking categories in Settings or applying any
    saved strategy or profile clears them. Those keys are still live because
    an agent with "Change strategy settings" on can set them, so saved
    strategies still neither capture nor restore them.

### Liquid-glass interface
- The whole app sits on a slow, living backdrop and its chrome is glass that
  actually refracts it: title bar, sidebar (with a gliding selection lens), top
  bar, stat tiles, dialogs, toasts and every tab strip. Tables keep a
  near-solid backing so rows stay easy to scan.
- Built for frame rate: lens maps are 64px (larger ones made Chromium
  re-decode them every frame — 13–21 fps), colour dispersion is reserved for
  the selection lenses, and repeated surfaces use a CSS frost instead of an
  SVG filter. `localStorage['krypt.glass'] = 'frost'` turns live glass off.

### README rewritten agents-first
- It leads with connecting your own AI, the paper → scoreboard → Go live path,
  the rails, and a "Get started in 5 minutes" that starts on Paper with no
  Kalshi account. The terminal, bot, 15m crypto, scripts, Agent Hub and remote
  control move to "Also included". Corrected claims: Discord Rich Presence was
  called optional (it is always on while Discord runs), profiles were said to
  carry Discord webhooks (they no longer do), the badges listed Windows only
  (CI also ships macOS and Linux), and credential encryption is now stated per
  OS (DPAPI on Windows, user-only files elsewhere).

### Fixes
- CI now runs the renderer (vitest) suite as well as typecheck and pytest.
- **A shared profile could arm live trading or leak your setup.** Profiles
  carried every main-engine key, so applying an imported "settings" file could
  set agent trade mode to live with approvals off, open the HTTP API, enable
  remote trading or live scripts, or raise the manual order caps — and an
  exported profile carried your Discord webhook URLs (anyone with the file
  could post to your channel), your Discord user id and Telegram chat id. The
  account mode, paper bankroll, agent, Autopilot, remote, AI-provider,
  webhook, live-switch, perps-farmer and terminal-cap settings are now never
  applied from, imported with or exported in a profile, and new profile
  snapshots store webhooks blank. Applying a profile patches only its own
  engine's settings, so the rest of your setup is left as it was.
- **History "P&L per run" could colour a losing run green.** The bars were
  drawn oldest-first but their colours were mapped newest-first.
- **Analyse always failed.** `_h_ai_analyze` called `terminal.market_detail`
  without its keyword-only `authed`, so every click raised `TypeError` before
  reaching the provider.
- **Every Anthropic call failed, Analyse and Autopilot alike.** The client the
  app hands the SDKs (so their calls are counted on the Privacy page) was an
  `httpx.Client`; anthropic 1.x requires an `httpx2.Client` and raised
  `TypeError` before sending anything. Both SDKs now get an `httpx2` client
  that is closed after each call, `httpx2` is pinned, and the real SDK clients
  are built and exercised offline by a test and by the build's `--selftest`.
- **New Gemini keys failed on the default model.** Google now serves the 2.5
  models only to keys that used them before; the default and suggestions are
  current models (`gemini-3.8-flash`, `gemini-3.5-flash-lite`,
  `gemini-3.1-pro-preview`), a saved 2.5 choice is kept, and a model error
  carries Google's own reason.
- **Test connection said OK for a model the key can't use.** It now fails, and
  names the problem, when the selected model isn't in the provider's listing.
- **Gemini Autopilot got a 400 on its first turn** with the research or
  settings tools on: a config-patch argument (an object with no fixed keys) is
  invalid in Gemini's schema. It is now declared as a JSON string and decoded
  back before the tool sees it.
- **A fair value given as a probability became a confident 1¢.** `0.62` rounded
  into the 1–99 band, kept its "cheap" verdict and was scored in the forecast
  ledger as 1%. Fractional, boolean, infinite and self-contradictory fair
  values are now absent, the verdict is `unclear`, and nothing is recorded;
  `Infinity` in a reply no longer crashes the analysis.
- **Run checks tested the default AI model, not yours**, so an Ollama user
  with a different model pulled got a red row and was told to paste a key.
  It now tests your provider and model, and a local failure points at the
  local server.
- **Run checks sent every saved AI key to its provider**, though the Privacy
  page says only the selected one is contacted. Now only the selected
  provider is tested; the others say they were not.
- **LM Studio's context guard trusted the wrong window.** It read the model's
  architectural maximum when the model wasn't loaded, from a listing up to 10
  minutes old. It now uses only the loaded context, re-reads a stale or
  unloaded listing, and assumes 4k when LM Studio won't say.
- **An OpenRouter error mid-run was recorded as a successful run.** An error
  inside a 200 (or a reply cut off before saying anything) now ends the run
  as an error, with its tokens still counted against the budget.
- **The backend bundle no longer ships the AI SDKs' source files** (1,379 for
  anthropic alone, paths that could exceed Windows' MAX_PATH in a deep
  install folder); it collects their modules only.
- **The Intel mac installer targeted a retired runner** (`macos-13`); it now
  builds natively on `macos-15-intel`.
- **Agent orders sent at once walked past the money caps.** Each HTTP
  connection vetted on its own, so five simultaneous `place_order` calls all
  read "$0 spent" and all went to Kalshi ($41.85 against a $10 daily cap); two
  approvals clicked together did the same, and so could the position cap, the
  loss stop and paper cash. Vet → send → record is now one critical section,
  and an order being approved still counts toward today's spend.
- **An agent could sell your own contracts.** Its sell allowance counted the
  buys it *asked* for, so a 1¢ buy that rested unfilled — or was cancelled —
  let it sell that many of the contracts you bought by hand. It now counts
  what its buys actually filled (re-read from Kalshi's fills before a sell),
  and a resting sell keeps counting in full until it is cancelled.
- **Practice trades could count toward real ones.** Agent ownership, spend and
  position checks ignored which account an order was placed on, so contracts
  an agent bought in practice could authorise it to sell the same number of
  your real ones after a switch — Paper trades production's own tickers, so
  the rows look identical. All of them are now scoped to the account mode the
  app is in, old demo rows count toward nothing, and a forecast recorded
  against the retired demo exchange can't back any buy.
- **An approval queued in one account mode could execute in the other.**
  Approving now refuses an order queued in a different mode than the app is
  in now (nothing is sent; it can only be rejected), and every waiting order
  shows PAPER or LIVE — in the app and in the phone `agents` listing. A phone
  order quoted in one mode is likewise refused in the other.
- **An approval whose re-check errored stayed "deciding" forever.** It is now
  closed as failed (nothing sent) or unknown (the send errored; still counted
  against the caps until you check Kalshi), and a row left mid-decide by a
  restart reads as failed.
- **The "spend real money" dialog said orders go through without asking**,
  even though each live agent order waits for approval by default. It now
  says what will happen under your approval setting.
- **Multi-Run live runners ignored the 15m "Real orders (LIVE)" switch.** A
  runner set to live placed real orders with that switch off, and the live
  banner, the mode pill and both Stop buttons read only the switch — so none
  of them showed it, and Stop did not stop it. The switch is now the master:
  a runner's live mode can only narrow it, and turning it off stops every
  runner. The banner names the live runners, the 15m page shows LIVE / PAPER /
  MONITOR by what is actually trading, and Multi-Run marks each live runner
  as "Real orders" or "Waiting for 15m LIVE" and asks before a runner starts
  spending.
- **Switches could show ON for a setting that was OFF.** The glass switch
  moved its thumb to the value a click asked for, so a cancelled "Go LIVE?"
  confirm, a refused config write or a rolled-back edit left it on the wrong
  side, and the next click asked to turn ON a switch that looked on already.
  It now only ever shows the value it is given.
- **A press longer than ~170 ms on a switch's thumb did nothing.** Any press
  and release that isn't a drag now toggles, however long it is; Space, Enter
  and the disabled state behave as before.
- **Turning Scripts' Paper mode off while "Scripts live" was on went straight
  to real orders** with no confirm (the master switch skips its confirm while
  Paper mode is on). It now asks, naming the account.
- **Switching to real money only mentioned the main bot.** The Go live confirm
  (Settings → Account, and the agents' Go live while the app is in Paper) now
  lists every arm that becomes real money: the main bot, 15m LIVE or live
  runners, agents set to live (with the approval state and Autopilot), live
  scripts, the perps farmer and remote trading.
- **The Settings "Auto-trading enabled" switch skipped the live confirm** and
  the check that the backend accepted the change. It now goes through the
  same path as the top bar's Start/Pause.
- **The sidebar said PAUSED while other engines traded.** It read only the main
  bot. The wallet status now names every armed engine ("LIVE · 15m · agents ·
  scripts"), and in Live the top bar carries a red LIVE pill listing the
  real-money engines, with details in its tooltip. Both read config only, so
  there's no new polling.
- **One crashing page could white-screen the app on every launch.** There was
  no error boundary, and the app reopens the last page. The page area now has
  one ("This page crashed": go to Dashboard, try again, reload), and the top
  bar and banners stay up. A page that crashes is never remembered as the page
  to reopen, and an unknown stored page id opens AI Agents. Each 3D scene has
  its own boundary and shows "3D view unavailable" when it fails (no WebGL, a
  chunk that won't load).
- **The Agent Hub and the background kept rendering while minimized or in the
  tray.** Main now tells the renderer when the window is minimized or hidden,
  and the 3D render loop and every CSS animation pause until it's back.
  Background throttling stays off, so the app's state polls stay fresh in the
  tray.
- The `.krypt-hint` text style used under several inputs was never defined, so
  those hints rendered at body size; it now matches the help text.
- `src/hub/text.ts` held a raw NUL byte, which made git treat it as binary.

### Pre-release audit: what four reviewers found, and the fixes
Four independent reviews (paper money path, AI agent rails, first-run UX,
packaging/upgrade) ran against the finished release. None found a way to send
a real order from Paper; these are what they did find.

**Money path**
- **A network blip could fill a resting paper order twice from the same
  offer.** A failed public book read came back as an *empty* book, which reset
  the order's seen depth, so the next good read counted the same offer as new.
  An unreadable book is now `None` (`kalshi_api.read_orderbook`) and is
  skipped; resting orders on the same level share the depth already taken; an
  older sweep read can't be applied after the entry fill. Fills are booked one
  row per price level, so the ledger's cost matches paper cash.
- **A live agent approval could fill on paper, then let that agent sell your
  real contracts.** If you pressed Back to Paper while an approval was being
  re-vetted, the send used whatever mode was current, but the row was recorded
  as a live fill — counted later as contracts the agent "owned". Agent sends,
  approvals, manual-ledger writes and every engine cancel/re-read after an
  await now carry the scope they were decided in.
- **The trade ticket names the mode it was filled in.** A ticket priced in
  Paper and sent after a switch to Live (or the reverse) is refused: "The app
  switched to Paper/Live — check the ticket again."
- **Switching to Live no longer lets anything sign before the key checks
  out.** `auth_ok` is false until the balance read succeeds, on a switch and at
  boot.

**AI agents**
- **Expired approvals stopped using up the daily caps.** An ignored approval
  expired on screen but kept counting all day, so one agent's ignored queue
  could block every other agent.
- **The daily loss stop fails closed.** A position with no bid, or whose read
  failed, now counts at its full cost instead of as no loss; if the live
  portfolio can't be read at all, buys are refused (exits never are).
- **A deleted or switched-off agent's paper positions no longer block the
  others,** and its card offers "Also close its N paper positions".
- **Settings → Reset no longer deletes your agents.** It reset the whole
  config, so every named agent, its guide and its token went with it (and the
  client configs pointing at those tokens broke). Reset now covers the bot's
  own settings only, the same slice a profile carries, and the dialog lists
  what resets and what is kept. Token files are pruned only when you delete an
  agent yourself.
- Rate limits are per agent under a shared ceiling, so one looping agent can't
  starve the others. Another agent's forecast id gets the same answer as a
  missing one. Model labels are kept per agent, not per client. Deleting the
  agent Autopilot runs as turns Autopilot off instead of quietly running it as
  Default. An agent card no longer shows a red LIVE badge while the app is in
  Paper.

**What you see**
- **Unknown is a dash, not $0.00.** With no key, a failed key or a stopped
  engine, the balance read as $0.00 — and the Dashboard then reported an
  all-time loss computed from that zero. No P&L is computed from an unknown
  balance now. Same for win and hit rates over zero trades, open trades with
  no P&L yet, and agent counts that haven't loaded.
- **Paper and real money are kept visibly apart.** Positions has a book picker
  and a PAPER/LIVE badge on every row ("open", not "live"); Dashboard's recent
  resolutions show the current book; shared stats text and the stats card say
  paper outside Live; the tray's Resume never arms Live trading — it opens the
  Dashboard instead.
- **Errors read as sentences.** No more "Error invoking remote method …:
  ValueError: …" — the backend sends a plain message plus a code, and every
  toast goes through one helper.
- **Closing the window says the app is still running** in the tray (once), and
  there is a real Quit in the title bar and in Settings.
- **One-click "Add to Claude Desktop" / "Add to Codex".** The app writes its
  entry into the client's config itself, after a timestamped backup, keeping
  every other entry and refusing a file it can't parse. In-app Autopilot is
  listed first for anyone without Claude Code or Cursor.
- Onboarding shows the disclaimer before the agent step, so nothing switches
  on before the risks are accepted; onboarding and the tour have their own
  crash guards; a failed startup read can no longer skip onboarding.
- The Guide gained "Paper vs Live" and "AI agents, in plain words", and lost
  buttons and presets that no longer exist.
- The Connections panel no longer flags an AI provider you never set up.

**Hardening and packaging**
- Renderer input to the backend is clamped on the remaining channels (filters,
  backtest configs, scripts, the optimizer, market links); "show in folder"
  takes no path any more, and the unused `config:replace` channel is gone.
- The installer workflow refuses a tag that doesn't match package.json — the
  release is named from package.json, so a stale version would have
  overwritten the previous release's installers.
- `capturetrail` is pinned in the frozen build; CI installs with `npm ci`.

### Trading across Kalshi's exchanges
Kalshi keeps your cash per exchange (general, crypto, combos, tennis &
baseball) and does not move it between them for you, so cash on general could
not back a crypto order — the 15-minute engine skipped every entry, and
anything else trading outside the exchange the money sat on was refused.

- **The app moves the shortfall before a live buy.** If the market's exchange
  can't cover the order (price plus a fee allowance), just the difference is
  moved from the exchange with the most cash, then the order goes. Every
  engine gets it — the auto-trader, 15-minute crypto, scripts, standing rules,
  the ticket, phone orders and AI agents — because it sits on the one live
  order path. On by default in Live (Paper has one pool of money); switch it
  off on the cash-by-exchange card, where the daily cap ($1,000 to start) is
  set too. Sells never wait on it. A transfer is never retried, and every
  move is logged and kept in the database.
- **AI agents can move funds themselves** with a new `move_funds` tool — live
  agents only, between your own exchanges, within the same daily cap.
  `get_status` now shows a live agent how your cash is split.
- The 15-minute engine sizes from the whole account when funds can be moved.
- **Cancels reach orders on every exchange.** Kalshi's cancel defaults to the
  general exchange, so a resting order on crypto, cancelled by id, came back
  "not found" and kept resting — the 15-minute engine's stale-order and
  exit-chase cancels included. Every cancel now names the order's market so
  Kalshi routes it. Verified on a real account: an order on the crypto
  exchange funded by the rail, cancelled, the money moved back.
- Moved money is waited for: Kalshi accepts a transfer a moment before the
  destination can spend it, so the order goes once the funds show (up to a
  few seconds).

### Real-key smoke test
The installed build was then run against a real Kalshi account: paper trades,
a signed balance read, a resting live order and its cancel, and a live 1-contract
buy and sell. These fixes came out of it:

- **A sold contract was booked at the other side's price.** Kalshi's fills now
  report the outcome a fill leaves you holding (`outcome_side`: selling YES
  produces "no"), and the deprecated `side` follows it. A YES sold at 1c was
  read as a NO fill at 99c, and the trade history booked **+$0.96 of profit on
  a trade that lost 2c**. Fills are now priced on the side of the order the app
  placed. This affected every terminal sell — the ticket, stop/take rules,
  phone orders and live agent exits; the 15m engine already handled it.
- **"Kalshi has no market called …" for a market that exists.** Right after a
  burst of searches, Kalshi's rate limit parked the public API, and the market
  page reported every failure as a missing market. A rate limit (429) also
  counted as "missing" in the check that refuses stop-losses on unknown
  markets. Missing now means Kalshi said so; anything else says to try again.
- **A live fill no longer shows as a gain for a few seconds.** The new
  position was paired with the cash from before the fill until the next
  balance poll (+$0.02 on a 2c buy); the balance is re-read right after a fill.

- **No more "-$1.18 / -100%" for the first seconds on Live.** Until the first
  balance read landed — at every launch and every switch to Live — the
  snapshot carried a placeholder $0 cash against the stored session baseline.
  The backend now says `balanceKnown: false` until it has read the balance,
  and everything computed from it is a dash until then. The stats webhook
  skips a post rather than send that zero.
- **Kalshi's order rejections read as sentences.** A refused order showed
  `HTTP 403: {'error': {'code': ...` in the toast; it now shows Kalshi's own
  message. Kalshi now requires a **location check for API trading**: when it
  is missing or expired, the app says to verify your location in the Kalshi
  app or on kalshi.com and resend — nothing in the app's settings can do it.

## 6.0.0 — 2026-08-25

The "trade it yourself" release. Everything up to 5.0 answered *should the bot act
on this one thing it is watching?*. This one adds the other half: a terminal for
any market you name, the prices to judge it against, a phone in the loop — and a
privacy stance the code now enforces rather than promises.

### Krypt Terminal (manual trading)
- **Discover any market**, not just the ones a scanner happened to observe:
  trending (ranked off the live tape, not a 24h counter still showing
  yesterday's finished events), closing soon, newest, most traded, watchlist.
- **A full market page** — live order book, trade tape, probability chart,
  microstructure and calibration panels, resolution-risk notes, your position,
  and a trade ticket.
- **Per-field provenance.** Every number says whether it came from our own
  websocket, a REST read this second, or a cached one. A price without an
  attribution is asking for trust the app is trying not to require.
- **Absent is absent.** Kalshi returns `yes_bid: 0` for an EMPTY book side and
  `last_price: 0` for a market that has NEVER traded. Coerced to numbers those
  are confident lies you would trade on, so they render as an em dash instead.

### Standing rules
- Stop loss, take profit and price alerts attach to a position. Thresholds are
  in **probability points**, not percent-of-cost: on a market that already is a
  probability, "get me out below 30¢" is the sentence a trader means.
- A stop watches the best **bid** on the side you hold — what you could
  actually sell into. A mid is a price at which nobody has offered to buy
  anything, and a stop that fires on one fires into a book that cannot fill it.

### Cross-venue (Polymarket, read-only)
- The same question priced on both venues, side by side.
- The matcher weights tokens by **rarity** and treats proper nouns as identity,
  because plain token overlap scored "Barack Obama" against "Michelle Obama" as
  a strong match while rejecting the true "Marco Rubio" pair — the boilerplate
  swamped the one word carrying the meaning. A mispair does not degrade
  gracefully; it renders as a large, inviting spread between two different
  questions.
- **Read-only on purpose**: trading Polymarket needs a Polygon wallet and a
  custody surface this app should not grow by accident, and it geoblocks US
  persons anyway. A price gap is **never** called an arbitrage — the two venues
  can settle the same English question differently.

### Remote control (Discord / Telegram)
- Check status, balance, positions, orders, rules and history — or quote and
  place a trade — from your phone, through a bot whose token you own.
- **Bound to one identity**: direct messages only, from the exact user id you
  paired (Discord) or the chat that completed a one-time pairing code
  (Telegram). Guild and group channels are ignored outright.
- **Reading and trading are separate permissions**, and trading is off by
  default. Turning on alerts does not turn on spending.
- **No order fires from a single message.** Every trade is quoted first and
  needs a confirmation code tied to that exact order, so an autocorrect or a
  message sent to the wrong window cannot trade.
- Orders run through the same rails as the desktop — size cap, notional cap,
  market status, and the "you cannot sell what you do not hold" check.

### Privacy: no telemetry
- **The anonymous P&L leaderboard is removed.** The app used to post profit and
  strategy settings to Krypt-owned Discord webhooks on a ~30-minute timer, on
  by default. There is now no analytics, no crash reporting, no usage
  reporting and no per-install identifier.
- This is **enforced, not promised**: a test fails the build if the module
  returns, if any backend file so much as mentions it, or if a hardcoded
  webhook URL appears anywhere in the backend.
- A new **Privacy screen** lists every host the app can contact, what it sends,
  when, how to switch it off — and a live count of how often it actually has.
- Discord Rich Presence remains, and is now stated plainly: it travels over a
  local pipe to your own Discord client, carries no account information at all,
  and stops when Discord does.

### Logs stop leaking credentials
- Log records are scrubbed on the way to disk, by **value** (the secrets
  currently loaded, wherever they appear) and by **shape** (Discord and
  Telegram token patterns, PEM private-key blocks, bearer headers) — so a token
  from a library we do not control, or one pasted into the wrong box, is caught.
- Kalshi order ids are deliberately **not** redacted. They are UUIDs and the
  single most useful thing in a trading log; blanket-redacting them would make
  every bug report unreadable to save nothing.

### Under the hood
- IPC input scrubbing moved out of `ipc.ts` into `electron/system/sanitize.ts`
  so it can actually be tested — `ipc.ts` imports `electron` and cannot load
  outside a real Electron process, which left the functions standing between a
  hostile renderer and a backend that spends money unreachable by any test.
- A **vitest** suite for the renderer and Electron-side helpers (`npm test`),
  alongside the existing Python tests. `npm run test:all` runs everything.
- The terminal contract lives in `shared/market.ts`, kept separate from the
  engine's `shared/types.ts` rather than growing a second half of
  half-populated fields onto it.

### Exchange balances, and a stuck-order fix
- **Fixed: a 15m entry could retry its cancel forever.** Requiring a terminal
  order status before booking "canceled" is right — booking a live order as
  dead is how contracts settle off the books — but on its own it gave the loop
  no way to STOP. An order Kalshi kept reporting as `resting` retried every
  poll indefinitely; a beta log showed the same order id repeating at ~4s
  intervals, drowning everything else. Kalshi stops matching at the close, so
  a resting order on a CLOSED market can never fill again — that is the
  terminating condition, and a confirmed fill still wins over it. The warning
  is also throttled now: a line inside a 4s poll is not a warning, it is a
  denial of service on the log file and on the diagnostics bundle.
- **Cash by exchange is always on screen.** Kalshi allocates collateral per
  exchange shard and does not rebalance for retail accounts, so "I have
  $2,000" is not one number — an order can only be filled on an exchange your
  money is on. The split now shows permanently on the portfolio and 15m crypto
  screens rather than only when a shard hits zero, which is the question a
  user has BEFORE it does.
- **Funds can be moved between any two exchanges from that bar** — pick a
  source, a destination and an amount. Same rails as before: a confirmation
  naming the exact figure and both engines, the button disabled in flight
  because the endpoint takes no idempotency key, and every check re-enforced
  in the backend, which refuses to overdraw the source on a freshly read
  balance. The link out to Kalshi's own page is kept beside it.
### Beta reporting
- **The diagnostics bundle now carries the log file, not just this session.**
  It read an in-memory buffer that starts empty on every launch — and the
  usual way a beta report arrives is "it broke, I restarted, here you go", at
  which point that buffer held nothing but startup chatter and the evidence
  was only on disk. It now includes the tail of `backend.log` as well, which
  survives the restart and is already scrubbed by the backend's own filter.
  Both are kept: the file has the backend's detail, the session buffer has the
  main-process and IPC lines that never reach it. Only the last 512KB of the
  file is read, so a 10MB log does not stall the button.
### Release audit: all 28 defects found and fixed
A 61-agent adversarial audit of the whole program raised 47 findings; each was
attacked by an independent skeptic and 36 survived, merging to 28 defects. The
whole set is fixed here — ten release blockers, a credential leak, an exposure
cap the engine could over-deploy past, five ledger defects that reported the
wrong money, three remote-control faults, two privacy-catalogue gaps and seven
wrong numbers on screen.
In almost every case the CORRECT implementation already existed elsewhere in
the same file — these were divergences from the codebase's own pattern.

- **A transient refusal no longer disarms a stop loss.** Every non-ok submit
  wrote `status='error'`, which is terminal: the armed-only query, claim,
  cancel and the stranded-rule recovery all require `armed`, so nothing ever
  re-armed it. A matching-engine halt or a failed portfolio read therefore
  switched a stop off for good, with the price free to gap. A refusal means
  nothing was sent, so the rule now stays armed; only a genuinely UNCONFIRMED
  send — which may be live on Kalshi — stops and asks for a human.
- **A still-live 15m entry is no longer booked "canceled".** A cancel that
  timed out or 5xx'd leaves the buy resting, and the follow-up read then says
  what any unfilled resting order says: `resting`, fill 0. Booking that as
  canceled resolved the row, and since open positions filter on unresolved and
  the main reconcile skips the 15m series, the order stayed live, filled and
  settled with no row, no stop-loss and no P&L — the same shape as the −$6.56
  incident that function's docstring records. It now requires a terminal
  status (or nothing left to fill) and otherwise keeps the row open to retry.
- **A live pair leg is no longer booked "error" when the LOOKUP fails.**
  `find_order_by_client_id` raises on a failed request and returns None only on
  a confirmed absence; collapsing both read "the lookup broke" as "no such
  order". The directional path always drew that distinction — this leg was the
  sole exception.
- **A question and its exact opposite no longer pair.** `above`, `below`,
  `over`, `under` are stopwords and lowercase, so direction reached neither the
  overlap score nor the proper-noun rule: measured on the shipped module, a
  threshold and its complement scored **1.000**, and a negated question 0.833.
  Their prices sum to ~100c by construction, so the panel rendered a permanent,
  maximum-width fake spread. Direction and negation are now disqualifiers; both
  cases now score 0.050 and every legitimate pair still matches.
- **Reconcile no longer crashes every cycle** once two local rows share one
  Kalshi position (a hand-buy on a market the bot already holds). It passed the
  per-ticker quote DICT into the numeric `mark_price_cents` column; sqlite
  refused the bind and the pass aborted mid-iteration, so orphan-closing,
  rescue and import all stopped and the inflated open count quietly blocked new
  entries. It now converts through `_side_mark_cents`, as the branch 30 lines
  below always did.
- **Real deci-cent book levels are no longer discarded.** The price parser
  rejected anything outside 1..99c, but the tapered 15m crypto series tick in
  0.1c below 10c and above 90c and the order layer accepts 0.1..99.9 as
  tick-valid. Against the repo's own recorded history, **6.7% of 300,441
  candles** close with a top of book inside the discarded band. The effect was
  not a missing number but a wrong one: with bids at 99.4/99.2/98.0 the first
  two vanished and 98.0 was reported as best bid, so a stop armed "below 99"
  sold into a bid that did not exist. Only the sentinels (0 and 100) are
  absent now.
- **Two exit rules can no longer sell more than is held.** The oversell guard
  was rebuilt empty on every pass and Kalshi's position does not shrink until a
  sell FILLS, so an exit still resting from an earlier pass was invisible. The
  live resting-sell size is now read once per pass and counted against what a
  rule may sell — failing OPEN if that read fails, since blocking every exit on
  an unreadable list would strand the protections entirely.
- **A hand-placed buy no longer reads as an instant day loss.** The account
  total used the bot-only open cost, which deliberately excludes manual rows,
  while cash comes from Kalshi and does fall on a manual fill — so the total
  dropped by the full cost of every hand-buy. That figure feeds the daily
  stop-loss: a $60 buy on a $500 account tripped a 5% day stop and halted the
  main engine, the 15m engine and every user script, with nothing lost.
- **The websocket no longer reports `connected` with no socket.** The
  silent-link watchdog returns from inside the `async with`, skipping the
  clean-up that sat after it; the quote and book accessors gate only on that
  flag, and order pricing prefers the websocket book over REST — so a ≥30s-old
  book was priced against as live for up to ~15s per fire. Now a `try/finally`,
  matching the sibling client that always had one.
- **The shard transfer is no longer auto-retried.** Its body carries no
  idempotency key, but the transport retries on timeout, 5xx and 429 for every
  method and re-signs each attempt — so one lost response could move the money
  two or three times while the UI reported failure. Order placement is safe
  only because it mints one client_order_id outside the loop; this had no
  equivalent and now opts out of retrying entirely.
- **A rejected webhook URL no longer leaks its token.** A Discord webhook's
  credential IS its last path segment, and `urlparse` returns no hostname for
  a scheme-less paste — so the fallback printed the whole URL at WARNING on
  every whale, momentum, order and stats event. That line lands in
  backend.log, is pushed to the Logs page, and ships inside the diagnostics
  bundle, which states in the same breath that secrets are never included.
  Fixed at both layers: the log line now reports scheme and host only (never a
  path, since a URL that failed the allow-list could be anything), and the
  scrubber gained a shape rule for Discord webhook URLs — neither of its two
  passes caught them before, because a webhook pasted into Settings is never
  registered as a known value and its token has no distinctive shape.
- **A partially-filled manual order is booked `partial`, not `filled`.**
  `filled` tells the rest of the app that nothing is still working on the
  book, and three systems act on that: the exposure cap values `filled` rows
  at cost rather than committed notional, so 10 of 100 contracts at 50c
  counted as $5 instead of $50 and the engine over-deployed past its own cap;
  the pending-order poll skips them, so nothing watched the live order; and
  Cancel All selects only `submitted`/`partial`, so the button that exists to
  flatten working orders would not touch it. Nothing demoted such a row
  afterwards either. Both manual-buy paths now use the same mapping the rest
  of the engine has always used, with the merge path judging the combined
  fill against the combined target.
- **A partial manual exit now books its realised P&L and its exit fee.** Both
  were computed and then written to no numeric column at all — they reached
  only an event note, which is never read back for money. So the gain
  vanished, later settlement recomputed P&L off the shrunk basis, and the
  row's recorded fees FELL after paying one. Selling 60 of 100 bought at 20c
  for 90c and letting the rest settle reported about −$8.45 on a sequence that
  netted about +$32.50. The contracts that left are now booked as a resolved
  row carrying their cost, their share of the entry fee plus the whole exit
  fee, and the realised amount, while the original keeps the remainder on its
  own basis.
- **A second manual buy on the same market merges its money, not just its
  contracts.** Cost, average price and fees stayed at the first buy's values.
  The 30s reconcile usually rewrote the basis and hid it, but a buy-buy-sell
  inside one window books P&L off the stale figure and resolves the row: 10 at
  30c plus 10 at 70c sold at 60c booked about +$8.90 on a trade that made
  about +$1.90.
- **The sell ticket quotes the entry fee it will actually charge.** The cost
  basis it quotes against is fee-exclusive, so subtracting only the exit fee
  overstated the result by exactly the entry fee — always in the user's
  favour, under a label reading "Realised P&L", while the portfolio screen
  says fees are already included. 100 at 50c sold at 60c quoted +$8.25 and
  booked +$6.50.
- **15-minute sizing is bounded by the shard that collateralises it.** Only
  cash on the crypto shard can back a crypto order, but `balance_pct` sizing
  read the account-wide sum: $1,950 general plus $50 crypto at 5% asked for
  ~$99 against $50, was rejected, and recomputed identically every window
  while the UI showed a healthy bankroll. The starved-shard banner stayed
  hidden too, because it tests for an affirmative zero rather than "not
  enough". Clamped only when the shard balance is known.
- **A corrected remote identity now takes effect.** The bot sync gated on
  liveness alone and `start()` returns early when a task is running, so it
  never re-assigned the identity — correcting a mistyped Discord user id did
  nothing, and DMs from the OLD id kept executing trades while the new one was
  ignored, with the panel showing the new value and no way to see the live
  one. A rotated bot token was never applied either. The sync now compares
  what the bot is actually running with, and a config change applies at once
  instead of waiting for a tick that no-op'd.
- **A Telegram pairing survives a restart.** Python only mutated its in-memory
  copy and emitted an event nothing listened to, so the pairing was lost on
  restart and wiped within a session by any config push — after which every
  rule alert was dropped silently and the user had to re-pair. Main now
  persists it, exactly as it does a script config patch.
- **The remote `orders` reply prints a usable order id.** It truncated to 10
  characters while `cancel` passes the token straight through to Kalshi, whose
  ids are 36-char UUIDs — so the only risk-reducing command available away
  from the desk could not be used at all.
- **A resting order's size is readable again.** The order parser read only
  the pre-August-2026 integer names, so every working order rendered its size
  as an em dash claiming Kalshi reported no remaining count, and the remote
  reply printed the literal string `None` — the user was asked to cancel
  blind. Chained on presence rather than truthiness, because 0 remaining is a
  real count on a filled order.
- **Provenance is per-row again.** The sweep cache hands out the same row
  objects for 45s and the copy taken from it was shallow, so a live quote
  wrote its value onto the copy but its provenance into the shared dict — a
  later request could return the REST number badged as our own websocket.
- **An exact cent amount transfers exactly.** `int(amount * 100)` floored the
  binary float rather than the cent grid, so $2.01 moved $2.00; about 6% of
  two-decimal amounts were a cent short, and the UI prefills two decimals. The
  deliberate sub-cent floor is unchanged — $1.239 still moves $1.23.
- **The credential test reports the account balance**, not shard 0's slice, so
  an account holding its collateral on the crypto shard no longer verifies as
  "balance $0.00".
- **A rule that cannot read the book now says so.** The failure branch wrote
  only a fresh timestamp, leaving the stale price beside it — and the panel
  gates its warning on a null price, so an armed rule matched no branch at
  all: a recent check, an old price, and no warning, while nothing had been
  evaluated.
- **Quote lifetime no longer interpolates across gaps.** Samples are only
  taken while the socket is up and the book valid, and every reconnect
  invalidates it, so an ordinary blip leaves a hole — which was charged to a
  single quote as if it had stood still. The panel's own note says gaps are
  never interpolated; now they are not.
- **The Privacy panel stops claiming zero for what it never measured.** Only
  two modules counted their calls, so eight catalogued hosts — including the
  crypto price feeds, which run every few seconds — showed a confident
  "0 calls / not called yet this session" while being contacted. Those
  clients now count, and a host with genuinely no measurement renders as an
  em dash rather than a zero, the same honest-null rule the prices follow.
- **The webhook allow-list matches the published catalogue.** Three Discord
  aliases were accepted while appearing nowhere on the Privacy screen, so a
  legacy `discordapp.com` webhook sent cash, portfolio, P&L and per-position
  cost to a hostname the "every host this app can contact" list never showed.
  A test now pins that every accepted host is catalogued.
- **The cross-venue comparison shows how old its Polymarket price is.** The
  Kalshi side is read live per request while the Polymarket side comes from a
  90s cache re-rendered on a 30s poll, so the panel could assert one venue was
  "currently" cheaper on a number up to two minutes old, with no age on
  either side.
### Kalshi's August 2026 API changes, audited against the changelog
- **Exchange sharding is handled**, and re-verified live: crypto (including
  KXBTC15M/KXETH15M) on shard 2, tennis and baseball on shard 3, everything
  else on 0. `/portfolio/balance` is now shard-scoped, so the balance read
  folds in the `balance_breakdown` — reading it unchanged would have
  understated cash the moment any collateral sat off shard 0, and that number
  feeds the daily stop-loss. Orders route with `exchange_index: -1`
  (auto-route by ticker). Positions, orders and fills are deliberately left
  unfiltered: there the index is a filter, and a shard-scoped read would have
  made the reconcile pass orphan-close every crypto position.
- **Fixed: block trades counted as whale signals.** Kalshi now stamps every
  print with `is_block_trade` (present on 1000/1000 of a live sample). A block
  is privately negotiated away from the book and printed afterwards — it
  carries a taker side and a large size, so it cleared every gate in the whale
  scanner, but nobody swept the public book, which is the entire premise of
  the signal. Blocks are large BY CONSTRUCTION, so the bias was systematic
  rather than occasional. They are now excluded from scanning and LABELLED in
  the terminal tape rather than hidden — it is still a real trade.
  The flag is carried through the websocket tape too, which is the path the
  scanner actually prefers.
- **Per-shard trading status is now a rail.** Kalshi halts a matching ENGINE,
  not the whole exchange, and `/exchange/status`'s top-level `trading_active`
  describes shard 0 only — so a crypto halt on shard 2 leaves it reading true.
  The order ticket now reads `exchange_index_statuses` and refuses an order
  into a stopped engine with a message saying so, rather than letting Kalshi
  return a bare rejection. It is enforced at submit (fresh read) as well as in
  the quote, on the desktop and over remote alike. An unreadable status is
  UNKNOWN and blocks nothing: refusing to trade because a status endpoint
  blipped would be a worse failure than the one it guards against.
- **You can move collateral between exchanges from inside the app.** Kalshi
  does not rebalance for retail accounts — auto-rebalancing is an
  institutional feature — so the fix for an unfunded shard was always a trip
  to their site. The warning now carries an amount box and a Move funds button
  that calls `/portfolio/intra_exchange_instance_transfer` directly, with the
  link out kept alongside it.
  Real money, so it is fenced accordingly: a confirmation dialog states the
  exact figure and both engines, the button is disabled in flight because the
  endpoint takes no idempotency key and a double click would move it twice,
  and NOTHING the renderer sends is trusted — the backend re-validates the
  amount and both shard indices and refuses to overdraw the source, reading
  the balance fresh to do it. Kalshi takes the amount in CENTICENTS (dollars ×
  10,000), a third money unit alongside the cents and dollar-strings already
  on the wire and the one where an off-by-100 moves a hundred times the
  intended amount; the conversion happens in exactly one place and a
  sub-cent remainder is dropped rather than rounded up.
- **The 15m crypto page warns about its own shard.** That page is where a user
  is looking when an entry is rejected, so the answer belongs there and not
  only on the portfolio screen. It names the exchange, prints the split across
  every shard, says how much to move — for one entry and for a full book of
  concurrent positions, as ceilings rather than estimates since a contract
  costs at most 99c — and links straight to Kalshi's exchange-balances page.
  It appears only on an affirmative $0: a banner raised on a balance we could
  not read would tell users to move money they already have.
- **Every shard message now names the page that fixes it.** Per-shard cash was
  already read and shown (the Cash card breaks down as "general $250 ·
  crypto $0"), and a starved shard already raised a warning — but nothing said
  where to go, and "move funds to that exchange on Kalshi" is not a
  destination. The portfolio warning now carries a button straight to Kalshi's
  exchange-balances page, and the rejection diagnosis and the 15m skip line
  both print the URL. It follows the ACTIVE environment, so a demo user is
  never sent to kalshi.com.
- **Entries are refused before they are sent when the shard holds no
  collateral.** Kalshi allocates collateral per exchange shard, so an account
  whose cash all sits on the general shard cannot open a crypto position — and
  the 15m engine would retry that doomed order every cycle. It now checks
  first and logs one clear line naming the shard and what to do. Both halves
  are free: the series-to-shard map fills itself from market reads the app
  already makes, and the per-shard balance comes from the existing balance
  cache, so nothing new runs in a path that fires seconds before a market
  closes. It FAILS OPEN on every unknown — no balance read yet, a key with no
  per-shard breakdown, or a series not yet seen — because blocking trading on
  a number we could not read is worse than the rejection it prevents.
- **`user not found` now explains itself.** A beta report on 2026-08-25 showed
  a BTC 15m entry rejected with `HTTP 400 user_not_found: <uuid>` — a member
  id and nothing else. It has two causes needing opposite fixes, so the app no
  longer guesses: it re-reads the balance, which is signed with the same
  credential but is NOT scoped to the market's matching engine. If the balance
  reads, the credential is fine and the engine hosting the market holds none
  of your collateral (Kalshi allocates it per shard, and crypto is shard 2) —
  the message names the shard, the $0.00, and where your cash actually is. If
  the balance fails the same way, the account itself is not recognised: a key
  deleted or rotated on Kalshi, or one created in the other environment, and
  the message says to re-add the keys instead. An undiagnosable case says so
  rather than inventing a cause. Applied to the 15m crypto engine, the manual
  ticket and remote alike.
- Checked and clear: none of the endpoints or fields Kalshi removed this
  summer are referenced anywhere (the multivariate lookup REST endpoint and WS
  channel, `/exchange/announcements`, `response_price_units`,
  `fractional_trading_enabled`, `resting_orders_count`, the `service` error
  field).
- Checked and clear: tick precision. Every one of 6,000 live markets surveyed
  — combo shards included — is `deci_cent` with a 0.1c step, which is exactly
  what the price parser rounds to. The centi-cent structure named in Kalshi's
  changelog is not live on any market yet.
### Release audit: the Kalshi field migration, and two false pairings
- **Fixed: every candle reported a null volume and open interest.** Kalshi's
  candle tier moved to `volume_fp` / `open_interest_fp` and dropped the legacy
  names; the parser read only the legacy ones. Prices kept parsing, so nothing
  looked broken — the chart tooltip just silently stopped showing contract
  counts. Measured 0/14 periods on live data, now 7/7. The live provider check
  now asserts volume too, because prices being right was never evidence the
  counts were.
- **Fixed: a websocket tick could zero out a real volume.** `_fp()` answers
  `0.0` for an absent field — correct for an order-book delta, wrong for a
  published count. A ticker message without `volume_fp` would have overwritten
  a market's REST volume with a confident `0`, attributed to our own feed.
  Absent now stays absent, and the REST read survives.
- **Fixed: settled markets reported no settlement value.** Same migration; it
  read only the removed cent field.
- **Fixed: "announce a run" was paired with "win the election".** Every
  cross-venue disqualifier required BOTH sides to state something, so a title
  that simply stayed silent counted as agreeing. Live 2026-08-25, this scored
  0.59 — confident — and rendered 23.0c against 1.95c. An absent qualifier is
  now unknown rather than agreement.
- **Fixed: a combined market was paired with its own single leg.** "Will Gavin
  Newsom and JD Vance be the 2028 nominees" matched "Will Gavin Newsom win the
  2028 Democratic nomination" at 0.78. P(A and B) ≤ P(A) by construction, so
  that pair manufactures a permanent one-directional "spread" rather than an
  occasional wrong number. Both bad pairs are gone and all ten legitimate ones
  survive.
- Audited and found correct: the fee formula (exact against Kalshi's published
  0.07·p·(1−p) across the whole 1–99c range), the order rails (negative, zero,
  NaN and oversized counts, out-of-range and infinite prices, selling what you
  do not hold — all refused), the remote confirmation flow, and the
  stop-loss-on-the-bid rule.
### Discover: one event can no longer fill a column
- **Fixed: "Closing soon" showed nothing but untraded index-ladder rungs.**
  A deep out-of-the-money rung carries `no_bid: 0.99`, which mirrors into a 1¢
  YES ask — and the filter asked only whether *either* side was quoted, so that
  phantom passed. Measured 2026-08-25: all 60 rows were NASDAQ-100 rungs with
  no bid, a 1¢ ask, no last trade and zero volume. A market now has to be
  genuinely actionable: a two-sided book, or one side with real volume or open
  interest behind it. Unknown volume stays unknown — it is not counted as
  evidence of trading, and not held against the market either.
- **Per-event cap across every discovery column.** A Kalshi event is often a
  strike ladder, not a question: 774 of the 999 markets closing within 6h that
  day were rungs of two ladders, all sharing one close time, so ranking by time
  to close handed them every slot. At most 3 markets from any one event now
  appear, and the column reports how many siblings it hid. Markets with no
  event ticker are not collapsed together — an unknown event is not evidence
  of a shared one.
- **The closing horizon widens on what survives**, not on what Kalshi returned.
  A 6h window can hold 999 markets and still yield an almost empty column once
  the untradeable ones are dropped; it now expands to 24h or 72h to fill.

---

## 5.0.0 — 2026-07-23

The "write your own strategy" release. 5.0 opens the trading engine up: a full
user scripting platform where your own Python strategies run behind the same
kind of hard money rails as everything else — plus a community referral pool
and cross-platform installers.

### Scripts tab (user scripting platform)
- **Python strategy scripts**: write (or AI-generate) your own strategy for
  the 15m crypto markets — plus an optional whale/momentum signal handler —
  and let it trade paper or live. Scripts run **sandboxed by default**: no
  filesystem, network, or import access.
- **Trusted mode (opt-in, dangerous)**: unlocks full un-sandboxed Python for
  a script, running in the process that holds your decrypted API key. Only
  for code you wrote or fully read; a warning modal stands in the way.
- **Money rails on every script, trusted included**: max entry price, max
  contracts per order, max open positions per script, and a per-script daily
  loss stop that auto-disables the script. Rails limit losses — they don't
  eliminate them.
- **In-app backtester**: replay any script over your recorded market data
  before it touches money — taker fills at the recorded ask, Kalshi fees
  included, same rails as live.
- **Live docs + AI prompt pack**: the scripting API reference is generated
  from the running engine, and a one-click context pack lets you draft
  scripts with an LLM. AI code can be confidently wrong — backtest it, paper
  it, read it.
- Scripts have their own master **"Scripts live" switch**, separate from the
  main auto-trading toggle. As always: no script, bundled or yours, comes
  with a proven edge.

### Community referral pool
- The in-app Kalshi referral is now drawn from an encrypted pool of links
  donated by community users (plus one owner link). Each install picks **one
  at random on first launch** and keeps it, stored encrypted — so for most
  installs the referral credit goes to a random community donor, not the
  authors. Docs and disclosures updated to match.

### Build & fixes
- CI now builds **Linux (AppImage/deb) and macOS (dmg, Intel + Apple
  Silicon)** installers alongside Windows and attaches all of them to the
  GitHub Release. The non-Windows builds are unsigned and less tested.
- Cross-order price rounding fixed, and orders are pinned to the environment
  they were placed on (regression-review findings).
- Readable tooltips on all 8 charts; video walkthrough card on the Guide page.

---

## 4.0.0 — 2026-07-16

The "point everything at the real edge" release. 4.0 is the product of a
measure-first cycle: every strategy surface in the app was backtested on real
recorded data, the losers were removed, and the machinery now centers on the
one statistically significant edge we could verify.

### The edge
- **Settlement Edge (★) strategies**: the settlement-model sniper with a
  fee-aware edge filter is now the flagship 15m strategy family, pinned first
  in the strategy library. It prices Kalshi's real settlement rule (the
  60-second CF index average) and only enters when the model's probability
  beats the ask by a configurable net-of-fees margin. Measured on 60 days of
  recorded production windows: the only strategy class that stays positive on
  walk-forward holdout. Calibration-checked: model P(up) matches realized
  outcomes at the extremes it trades.
- **Model calibration auto-pause**: model-mode entries pause automatically
  when recent live predictions stop hitting.

### Multi-Run + Coin Optimizer
- **Multi-Run**: several strategies trade different coins in parallel, each
  with its own config, mode (paper/live), P&L attribution and per-runner
  settings panel (bet size, stop-loss, take-profit, entry style…).
- **Coin Optimizer**: sweeps a 144-candidate strategy corpus per coin and
  hour-bucket over your recorded history (with a walk-forward holdout that
  catches overfits) and assembles the best 24h schedule; scheduled runners
  execute it live. Runs in a subprocess so optimization can never starve the
  trading loop.
- **Turbine strategy library**: 38 imported community 15m strategies +
  indicator features (VWAP/EMA/SMA/MACD/RSI/velocity), all backtestable on
  your own recorded data.

### Trading engine hardening (adversarial money-path audit)
- Per-runner fixed order sizes are honored (a "1 contract" runner could
  previously inherit %-of-balance sizing and over-buy) and all per-runner
  config overrides are range-clamped like the base config.
- Positions snapshot their exit rules (stop-loss/take-profit/exit threshold)
  at entry — editing or deleting a runner can no longer silently change a
  live position's protection.
- Closed positions in the non-active environment are settled every tick (an
  env switch can no longer strand a position), and rows stuck unsettleable
  long past close are reaped instead of leaking slots/exposure/coins.
- Paper maker entries fill at the posted limit, not the ask — paper P&L no
  longer flatters what live would do.
- Kalshi API usage level auto-upgrades to Advanced (3× order throughput).
- Hot paths hardened against RPC-timeout starvation.

### Removed (measured, found wanting)
- **Perps research program**: an 11-strategy audit on real recorded perps
  data found zero profitable configurations (fees exceed every measurable
  edge; funding ~zero; books index-pegged), re-verified on 10 more days of
  data. The recorder, strategy builder and research tables are gone. The
  maker-only **volume farmer stays** — it earns Kalshi's one-time perps
  signup reward (trade $50 → $25) for a few cents in fees, then halts itself.
- **HF book recorder / trailing exits**: the exit-latency study concluded the
  15m edge is entirely entry-side — hold-to-settlement beats every realizable
  trailing exit. The recorder and its bulky table are gone (dropped on first
  launch; the database VACUUMs the space back).

### Quality of life
- Positions, trade history and 15m rows deep-link to their Kalshi market page.
- Multi-source spot feed for the 15m tab (Kalshi CF index stream → Coinbase
  WS → REST fallbacks) with the exact settlement average sharpening the model
  in the final seconds before each window closes.
- Test suite: 588 Python tests (from ~150 at 3.x), including regression tests
  for every money-path fix above.

**Upgrade note**: the first launch after upgrading drops the removed research
tables (perps ticks/trades/candles/funding/positions, HF book ticks) and
VACUUMs the database — expect a one-time pause and a smaller DB file.

---

## 3.x — 2026-06

Multi-page Electron app: scanner engine (whales + momentum), 15m Crypto
monitor + executor with paper mode, fee-aware backtesting on self-recorded
data, strategy presets ranked by measured edge, DPAPI credential encryption,
DB maintenance, packaging fixes. See git history for details.
