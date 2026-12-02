
import type { TerminalApi } from './market';
import type { McpAgent } from './agents';

/** The app-wide account mode, and the master switch over every engine.
 *  'paper' = Kalshi production's real prices, imaginary money: no engine,
 *  agent, rule or phone order can send a real order. 'live' = the user's real
 *  Kalshi account; each engine's own live switch can only narrow it. */
export type AccountMode = 'paper' | 'live';

/** The ledger scope a stored row belongs to (`kalshi_env` in the database).
 *  'paper' and 'production' (Live) never mix in any view, cap or ownership
 *  rule. 'demo' is Kalshi's retired demo exchange: history only. */
export type BookEnv = 'paper' | 'production' | 'demo';

export type OrderStyle = 'limit_cross' | 'limit_mid' | 'market';

/** Who opened a position.
 *  - whale/momentum/convergence — the engine's own scanners
 *  - external — imported from Kalshi; opened outside this app
 *  - manual   — placed by hand from the Terminal. Recorded so the reconciler
 *               does not adopt it as `external`, and excluded from the bot's
 *               win rate and daily stop-loss (see db.aggregate_stats). */
export type SignalSource =
  | 'whale' | 'momentum' | 'convergence' | 'external' | 'manual';

/** One composed entry condition in the rule builder: `<field> <op> <value>`.
 *  field = a crypto snapshot key (favoritePrice, macdHist, rsi, minsLeft, …). */
export interface RuleCondition {
  field: string;
  op: '>=' | '<=' | '>' | '<';
  value: number;
}


export interface TraderConfig {
  /** Paper | Live. A personal key: never exported in, or applied from, a
   *  profile, and no AI agent can write it. */
  accountMode: AccountMode;
  /** The paper account's starting balance; Reset puts the book back on it. */
  paperBankrollUsd: number;
  /** Live: before a buy, move the shortfall onto the exchange shard the market
   *  trades on (python/shard_rail.py). On unless switched off. Personal, and
   *  no AI agent can write it or its cap. */
  shardAutoMove?: boolean;
  /** Daily cap on automatic + agent shard moves, USD. */
  shardAutoMoveMaxUsdDay?: number;
  enableTrading: boolean;
  autoUpgradeApiLevel?: boolean;   // auto-request Kalshi's Advanced API usage level (3x order throughput) once eligible

  tradeWhales: boolean;
  tradeMomentum: boolean;
  tradeConvergence: boolean;

  minEdgePtsWhale: number;
  minEdgePtsMomentum: number;
  minConfidenceWhale: number;
  minConfidenceMomentum: number;
  feeAwareEdge?: boolean;          // subtract the Kalshi taker fee from edge before the min-edge gates
  maxEntrySlippageCents?: number;  // reject entries priced more than N¢ past the signal price; 0 = off
  minMarketVolume?: number;        // skip signals on markets with lifetime volume below this; 0 = off
  maxTradeAgeMin?: number;         // only count tape trades younger than N minutes (whales + clusters)
  minEntryPriceCents: number;
  maxEntryPriceCents: number;
  maxResolutionDays?: number; // skip markets resolving more than N days out; 0 = off
  allowedMomentumSignalTypes: string[];
  allowedCategories: string[] | null;
  allowedWhaleCategories: string[] | null;
  allowedMomentumCategories: string[] | null;
  contrarianOnly: boolean;

  sizingMode: 'percent' | 'fixed';
  fixedTradeUsd: number;
  baseSizeFraction: number;
  minSizeFraction: number;
  maxSizeFraction: number;
  sizingBaseEdge: number;
  sizingMaxEdge: number;
  hardMaxPositionUsd: number;
  minCashReserveFraction: number;

  orderStyle: OrderStyle;
  crossSpreadFallbackOffset: number;
  orderExpirationSec: number | null;

  maxOpenPositions: number;
  maxPositionsPerEvent: number;
  maxDailyNewPositions: number;
  unlimitedDailyNewPositions: boolean;
  maxTotalExposureFraction: number;

  tradeScanInterval: number;
  positionPollInterval: number;
  balancePollInterval: number;
  resolutionCheckInterval: number;
  whaleScanInterval: number;
  momentumScanInterval: number;
  marketRefreshInterval: number;

  maxSignalAgeSec: number;

  startBankrollUsd: number;
  stopLossOnDay: number;
  stopLossOnDayPct?: number; // daily stop as a fraction of the day-start total (0..1); tighter of the two limits binds; 0 = off
  takeProfitOnDay: number;

  tradingHoursEnabled: boolean;
  tradingHoursStart: string;
  tradingHoursEnd: string;
  tradingDays: string[];
  tradingTimezoneOffsetMin: number;

  minWhaleUsd: number;
  minEntryPriceFrac: number;

  eventWebhookUrl: string;
  statsWebhookUrl: string;
  whaleWebhookUrl: string;
  momentumWebhookUrl: string;
  statsPushInterval: number;
  statsChartWindowHours: number;
  enableDiscord: boolean;

  crypto15mEnabled?: boolean;
  crypto15mLive?: boolean;
  crypto15mSizingMode?: 'fixed' | 'balance_pct';
  crypto15mOrderSize?: number;
  crypto15mBalancePct?: number;
  crypto15mMaxLossPct?: number;
  crypto15mMaxTotalPct?: number;             // aggregate cap: total committed 15m cost ≤ this fraction of bankroll; 0 = off
  crypto15mMaxConcurrent?: number;
  crypto15mAssets?: string[] | null;        // which assets the executor may enter (null = all)
  crypto15mRunners?: Crypto15mRunner[] | null;  // Multi-Run: parallel per-coin runners (null = single default runner)
  crypto15mDirectionMode?: 'favorite' | 'contrarian' | 'model';
  crypto15mModelMinProb?: number;                // sniper: min model probability for the bought side (0.5–1)
  crypto15mModelMinEdgeCents?: number;           // sniper: min fee-adjusted edge vs the ask (¢)
  crypto15mModelFinalMinute?: boolean;           // sniper: allow final-60s entries with ≥30 settlement prints + 3σ certainty
  crypto15mModelMidwindow?: boolean;             // mid-window model entries — OFF by default (replayed on 19,819 windows: no edge); paper research only
  crypto15mModelAutopause?: boolean;             // sniper: auto-pause entries when rolling calibration drops below break-even
  crypto15mTimeDelayMin?: number;
  crypto15mEntryThreshold?: number;
  crypto15mStrictThreshold?: boolean;            // hard floor: the price actually paid must be ≥ entryThreshold (two-sided book required)
  crypto15mEntryMax?: number;
  crypto15mExitThreshold?: number;
  crypto15mStopSlippageCents?: number;
  crypto15mTakeProfitCents?: number;             // per-bet: sell when the held side reaches this price (¢); 0 = off
  crypto15mStopLossPct?: number;                 // per-bet: sell when down >= this fraction of entry cost (0..1); 0 = off
  crypto15mSessionTakeProfitUsd?: number;        // halt new 15m entries once this session's realized 15m P&L hits $this; 0 = off
  crypto15mMinRsi?: number;                      // direction-aware RSI confirmation (0–100); 0 = off
  crypto15mMinMacdHist?: number;                 // direction-aware MACD-histogram confirmation (magnitude); 0 = off
  crypto15mMinDeltaPct?: number;
  crypto15mEntryDiff?: number;
  crypto15mEntryStyle?: 'maker' | 'taker';
  crypto15mMakerCancelMin?: number;
  crypto15mHoursStartUtc?: number;
  crypto15mHoursEndUtc?: number;
  crypto15mHours?: number[] | null;         // explicit UTC hours (0-23) to trade; null = use the window above
  crypto15mRecordSignals?: boolean;
  mainRecordSignals?: boolean;             // record whale/momentum signals while the app runs (forced on when trading is enabled)
  // Perpetual futures (Kalshi margin API) — passive market-data recorder.
  // Public REST always reads production (unauthenticated) so research data
  // flows in any env; the WS accelerator follows the active env's creds.
  perpsWsEnabled?: boolean;
  // Perps volume farmer — maker-only two-sided quoting for the in-app volume
  // rewards. Loss-budgeted volume engine, auto-halts when measured cost per
  // $ of volume exceeds perpsFarmMaxCostBps or the daily loss cap.
  perpsFarmEnabled?: boolean;
  perpsFarmSymbol?: string;
  perpsFarmClipContracts?: number;
  perpsFarmMaxInventoryContracts?: number;
  perpsFarmDailyLossUsd?: number;
  perpsFarmDailyVolumeUsd?: number;        // 0 = no daily volume target
  perpsFarmLifetimeVolumeUsd?: number;     // stop for good at this ALL-TIME volume (the one-time reward); 0 = off
  perpsFarmMaxCostBps?: number;
  perpsFarmMaxFeeBps?: number;             // pre-trade gate: only farm while the charged maker fee ≤ this (0 = off)
  crypto15mIndicatorDetect?: boolean;            // compute underlying MACD/RSI (rule fields, detection-only)
  crypto15mSpotWs?: boolean;                     // Coinbase WS spot feed (BRTI proxy) + final-minute settlement tracker
  crypto15mArbDetect?: boolean;                  // detect Up+Down ≠ $1 arbitrage
  crypto15mArbMinEdgeCents?: number;             // minimum edge (cents) to flag an arb
  crypto15mUseRules?: boolean;                   // use the composed rule-set as the entry gate
  crypto15mRules?: RuleCondition[];              // composed entry conditions (all AND-ed)
  // Pairs — temporal complement accumulation (buy YES on dips + NO on peaks;
  // matched pairs settle at exactly $1, so blended cost < ceiling = locked profit)
  crypto15mPairsEnabled?: boolean;
  crypto15mDirectionalEnabled?: boolean;         // favorite/contrarian engine; false = pairs-only mode
  crypto15mPairsCeilingCents?: number;           // max blended YES+NO cost per pair (¢)
  crypto15mPairsDipCents?: number;               // a leg buys only this far below its rolling median (¢)
  crypto15mPairsClip?: number;                   // contracts per leg
  crypto15mPairsFirstLegMinCents?: number;       // never start a pair below this ask (strong favorite = trend, not seesaw)
  crypto15mPairsFirstLegMaxCents?: number;       // never start a pair above this ask (¢)

  // ── User strategy scripts (Scripts tab) ─────────────────────────────
  // Scripts themselves live in the backend DB; these are the engine master
  // switch + the money rails applied to EVERY script (sandboxed or trusted).
  scriptsLiveEnabled?: boolean;     // master: scripts may place orders
  scriptsPaperMode?: boolean;       // simulate script entries as paper (dry_run) rows
  scriptPollSec?: number;           // engine cadence, seconds (2–3600)
  /** Rails on HAND-placed orders from the Terminal. Enforced in the python
   *  backend, not here — the renderer is assumed hostile. The two guard
   *  different mistakes: contracts catches a fat-fingered count, notional
   *  catches the money, and both have to be able to bind. */
  /** Remote control from Discord / Telegram. Reading and trading are separate
   *  permissions on purpose: switching the bots on so you can check positions
   *  from a phone must not also let a chat app spend money. */
  remoteDiscordEnabled?: boolean;
  remoteTelegramEnabled?: boolean;
  remoteTradingEnabled?: boolean;
  remoteAlertsEnabled?: boolean;
  /** The ONLY Discord user id the bot will answer. */
  remoteDiscordUserId?: string;
  /** Set by the Telegram pairing handshake, not typed by hand. */
  remoteTelegramChatId?: string;

  /** AI market analysis (Terminal). The API KEY is deliberately not here:
   *  it lives in the backend's encrypted credential store, because this
   *  object is written to settings.json, which profile export and the
   *  version-change backup both copy in the clear. */
  aiProvider?: 'anthropic' | 'openai' | 'openrouter' | 'gemini' | 'ollama' | 'lmstudio';
  aiModel?: string;
  /** Off by default. It costs more per analysis and it sends the market
   *  question to the provider's search — a decision the user makes, not
   *  one they discover on a bill. */
  aiWebSearch?: boolean;

  /** AI agents over MCP. Off until switched on; once on the trade mode starts
   *  at PAPER (real books, imaginary money). Live is a separate deliberate
   *  choice. The bearer token is in the backend's encrypted store, not here.
   *  The caps below are the agent's own and stack on the terminal caps. */
  mcpEnabled?: boolean;
  mcpPort?: number;
  mcpTradeMode?: 'off' | 'paper' | 'live';
  mcpMaxOrderUsd?: number;
  mcpDailySpendUsd?: number;
  mcpMaxPositions?: number;
  /** Net of Kalshi's fee, per contract. */
  mcpMinEdgeCents?: number;
  /** Realised today + open losses at which agent buys stop for the UTC day. */
  mcpDailyLossUsd?: number;
  /** Live agent orders wait for the user's approval. On by default. */
  mcpLiveApproval?: boolean;
  /** The plain HTTP API (/api/v1) on the same loopback listener and token.
   *  Off by default; every call runs through the MCP dispatcher's rails. */
  mcpHttpEnabled?: boolean;
  /** Autopilot: an agent run on a timer with the AI analysis key. Off by
   *  default; the only AI call that happens without a click. */
  autopilotEnabled?: boolean;
  autopilotIntervalMin?: number;
  autopilotMaxRunsPerDay?: number;
  autopilotDailyTokenBudget?: number;
  autopilotMaxSteps?: number;
  autopilotMission?: string;
  /** Which named agent Autopilot runs as (its guide and rules apply). */
  autopilotAgentId?: string;
  /** The user's own AI traders (shared/agents.ts): a guide, rules that only
   *  narrow the caps above, a paper/live mode under mcpTradeMode, and a
   *  token of their own in the backend's encrypted store — never here. The
   *  built-in Default agent holds the original token. Personal: never in a
   *  profile; protected: no agent can write it. */
  mcpAgents?: McpAgent[];
  /** What else an agent may do — each the user's switch, each off by
   *  default. No agent can change these (mcp_* keys are protected). */
  mcpAllowResearch?: boolean;
  mcpAllowScripts?: boolean;
  mcpAllowScriptRun?: boolean;
  mcpAllowConfig?: boolean;
  mcpAllowLiveSwitches?: boolean;

  terminalMaxContracts?: number;
  terminalMaxNotionalUsd?: number;
  scriptMaxEntryCents?: number;     // hard cap on any script submit price (1–99)
  scriptMaxContracts?: number;      // per-order size cap
  scriptMaxOpen?: number;           // open positions per script
  scriptDailyLossUsd?: number;      // per-script realized daily loss → auto-disable (0 = off)
  scriptMaxEnabled?: number;        // concurrently enabled scripts
}

export interface CredentialsState {
  env?: 'production';
  hasApiKey: boolean;
  hasRsaKey: boolean;
  apiKeyPreview: string;
  fingerprint: string;
  /** Which kind of private key is saved. Kalshi creates Ed25519 by default. */
  keyType?: 'rsa' | 'ed25519' | null;
}

/** Why a credential test failed, as something to act on (python/kalshi_key_check.py). */
export interface CredentialDiagnosis {
  code:
    | 'key_not_found' | 'bad_key_id' | 'bad_signature' | 'clock_skew'
    | 'forbidden' | 'rate_limited' | 'kalshi_down' | 'bad_key_file' | 'network'
    | 'no_credentials' | 'unknown';
  title: string;
  fix: string;
}

export interface CredentialsTestResult extends ActionResult<{ env: 'production'; balanceUsd: number }> {
  diagnosis?: CredentialDiagnosis;
}

/** The one Kalshi key slot (production). `current` is the ledger scope the
 *  backend is trading in right now. */
export interface CredentialsStatusAll {
  current: 'paper' | 'production';
  production: CredentialsState;
}

export interface CredentialsInput {
  apiKey: string;
  rsaPem: string;
}

/** The paper account at a glance (backend `paperStatus`, local only). */
export interface PaperStatus {
  accountMode: AccountMode;
  /** The starting balance in effect for the current paper book. */
  bankrollUsd: number;
  /** The setting: what the next Reset starts from. */
  nextBankrollUsd?: number;
  cashUsd: number;
  restingOrders: number;
  hasKalshiKey: boolean;
}


/** Which engine a profile configures. Legacy profiles (no kind) are 'main'. */
export type ProfileKind = 'main' | 'crypto15m';

export interface Profile {
  id: string;
  name: string;
  description?: string;
  kind?: ProfileKind;
  createdAt: string;
  updatedAt: string;
  config: TraderConfig;
  builtin?: boolean;
}


export interface AppState {
  config: TraderConfig;
  activeProfileId: string | null;
  activeCrypto15mProfileId: string | null;
  customProfiles: Profile[];
  startMinimized: boolean;
  startWithWindows: boolean;
  enableDiscordRpc: boolean;
  acceptedDisclaimer: boolean;
  windowBounds: { x: number; y: number; width: number; height: number } | null;
  /** Tickers the user is watching in the Terminal. Lives in app state rather
   *  than TraderConfig because it is a workspace, not a strategy — a profile
   *  must never carry (or overwrite) someone's watchlist. */
  terminalWatchlist: string[];
  /** The "still running in the tray" notice has been shown once. Closing the
   *  window only hides it, and the first time that happens the user is told
   *  so — after that, never again. */
  trayHintShown?: boolean;
  /** The onboarding revision this user has been through (shared/onboarding.ts).
   *  Lower than ONBOARDING_REVISION → it opens once more on launch. */
  onboardingSeen?: number;
}


export type BackendStatus =
  | 'stopped'
  | 'starting'
  | 'running'
  | 'restarting'
  | 'crashed';

export interface BackendInfo {
  status: BackendStatus;
  pid: number | null;
  startedAt: string | null;
  lastError: string | null;
  pythonOk: boolean;
  authOk: boolean;
}

export interface AccountSnapshot {
  cashUsd: number;
  portfolioUsd: number;
  totalUsd: number;
  apiTier?: string | null;   // Kalshi API usage tier (basic|advanced|expert|…); advanced = 3x order throughput
  balanceSyncing?: boolean;  // an order just filled or settled — ledgers catching up; totals may transiently dip
  /** false = no successful balance read behind these numbers (no key in
   *  Live, auth failed, still starting). The renderer shows a dash and
   *  computes no P&L from them. Absent on older backends: the renderer then
   *  decides from auth state. */
  balanceKnown?: boolean;
  startBankrollUsd: number;
  bankrollSource?: 'user' | 'auto' | 'live' | 'paper';
  /** Which book these numbers are. */
  accountMode?: AccountMode;
  roiPct: number;
  realizedPnlUsd: number;
  todayPnlUsd?: number;
  alltimePnlUsd?: number;
  todayBaselineUsd?: number | null;
  alltimeBaselineUsd?: number | null;
  todayWins?: number;
  todayLosses?: number;
  unrealizedPnlUsd: number;
  openCostUsd: number;
  feesUsd: number;
  wins: number;
  losses: number;
  winRate: number;
  pendingCount: number;
  openCount: number;
  resolvedCount: number;
  totalOpened: number;
  /** Per ledger scope. `demo` is Kalshi's retired demo exchange (history). */
  byEnv: { paper: AccountByEnv; production: AccountByEnv; demo?: AccountByEnv };
  sessionPnlUsd?: number;
  sessionRoiPct?: number;
  sessionBaselineUsd?: number;
  sessionStartedAt?: string;
  sessionRunId?: number;
  /** Cash per Kalshi exchange shard, keyed by index. `totalUsd` is money the
   *  account has; THIS is money a given order can actually spend, because
   *  Kalshi allocates collateral per shard and never rebalances it for retail.
   *
   *  `null` means UNKNOWN — no successful balance read yet, or a
   *  subaccount-restricted key whose response carries no breakdown. It is
   *  never `{}` standing in for "every shard is empty", so a consumer must
   *  render nothing rather than $0.00 on a null. */
  shardCash?: Record<string, { name: string; cashUsd: number }> | null;
  /** Kalshi's own move-collateral page (sent by the backend: the renderer
   *  names no hosts). */
  shardTransferUrl?: string;
}

export interface BotRun {
  id: number;
  kalshiEnv: BookEnv;
  startedAt: string;
  endedAt: string | null;
  startCashUsd: number;
  startPortfolioUsd: number;
  startTotalUsd: number;
  endCashUsd: number | null;
  endPortfolioUsd: number | null;
  endTotalUsd: number | null;
  pnlUsd: number;
  tradesOpened: number;
  tradesWon: number;
  tradesLost: number;
  isActive: boolean;
}

export interface BotRunsResponse {
  runs: BotRun[];
  activeRunId: number;
  activeRun: BotRun | null;
}

export interface AccountByEnv {
  wins: number;
  losses: number;
  realizedPnl: number;
}

export interface PnlPoint {
  at: string;
  cashUsd: number;
  portfolioUsd: number;
  totalUsd: number;
  realizedPnlUsd: number;
  openPositions: number;
}

export interface BotPosition {
  id: number;
  signalSource: SignalSource;
  signalId: number;
  ticker: string;
  eventTicker: string;
  title: string;
  category: string;
  direction: 'yes' | 'no';
  action: 'buy' | 'sell';
  targetContracts: number;
  limitPriceCents: number;
  filledContracts: number;
  avgFillPriceCents: number | null;
  costUsd: number;
  feesUsd: number;
  clientOrderId: string;
  kalshiOrderId: string | null;
  status:
    | 'submitted'
    | 'partial'
    | 'filled'
    | 'canceled'
    | 'expired'
    | 'gone'
    | 'error'
    | 'dry_run';
  confidence: number;
  /** null for rows no signal produced (manual, imported): no edge was claimed. */
  edgePts: number | null;
  signalPriceCents: number;
  resolved: boolean;
  outcomeCorrect: number | null;
  settlementUsd: number | null;
  pnlUsd: number | null;
  /** Current price of the held side, in cents (live mark). Null until marked. */
  markPriceCents: number | null;
  /** Unrealized mark-to-market P&L for an open filled position; null when resolved/unmarked. */
  livePnlUsd: number | null;
  balanceBeforeUsd: number | null;
  kalshiEnv: BookEnv;
  createdAt: string;
  lastUpdated: string;
  resolvedAt: string | null;
  error: string | null;
}

export interface SignalRow {
  id: number;
  source: SignalSource;
  ticker: string;
  eventTicker: string;
  title: string;
  category: string;
  direction: 'yes' | 'no';
  priceCents: number;
  confidence: number;
  edgePts: number;
  signalType?: string;
  dollarValue?: number;
  createdAt: string;
  resolved: boolean;
  outcomeCorrect: number | null;
  pnlEstimate: number | null;
  traded: boolean;
}

export interface ScannerStats {
  whales: { total: number; sent: number; resolved: number; winRate: number };
  momentum: { total: number; sent: number; resolved: number; winRate: number };
  marketsTracked: number;
  lastWhaleScanAt: string | null;
  lastMomentumScanAt: string | null;
  lastTradeScanAt: string | null;
}

export interface LogEntry {
  ts: string;
  level: 'DEBUG' | 'INFO' | 'WARN' | 'ERROR' | 'CRITICAL';
  source: 'main' | 'backend' | 'trader' | 'whale' | 'momentum' | 'discord';
  msg: string;
}

export interface ActionResult<T = void> {
  ok: boolean;
  message?: string;
  data?: T;
}


export interface Crypto15mConstants {
  timeDelayMin: number;
  entryThreshold: number;
  exitThreshold: number;
  entryMax: number;
  minDeltaPct?: number;
  entryDiff: number;
  directionMode?: 'favorite' | 'contrarian';
  entryStyle?: 'maker' | 'taker';
  hoursStartUtc?: number;
  hoursEndUtc?: number;
  indicatorDetect?: boolean;
  arbDetect?: boolean;
  useRules?: boolean;
}

export interface Crypto15mAsset {
  asset: string;
  series: string;
  spotUsd: number | null;
  open15mUsd: number | null;
  deltaUsd: number | null;
  deltaPct?: number | null;
  hasMarket: boolean;
  ticker: string | null;
  closeTime: string | null;
  minsLeft: number | null;
  upProb: number | null;
  downProb: number | null;
  favorite: 'up' | 'down' | null;
  favoritePrice: number | null;
  entryCost: number | null;
  yesBid?: number | null;
  yesAsk?: number | null;
  inWindow: boolean;
  signal: boolean;
  openMarketCount: number;
  error: string | null;
  // timing + cross-asset correlation (optional rule-builder fields)
  hourUtc?: number | null;       // current UTC hour 0-23
  peersAgree?: number | null;    // 0..1 — fraction of other coins favoring the same side
  marketBias?: number | null;    // -1..1 — market-wide up/down lean (breadth)
  // Up+Down ≠ $1 arbitrage (market-neutral edge, detection-only)
  upAsk?: number | null;         // best ask to BUY the up/yes side (0..1)
  downAsk?: number | null;       // best ask to BUY the down/no side (0..1)
  arbEdgeCents?: number | null;  // 100 − (upAsk+downAsk)*100; > 0 = buyable arb (gross of fees)
  arbSignal?: boolean;           // arbEdgeCents >= the configured minimum
  // underlying technical indicators (MACD/RSI on the 1-min underlying; rule fields)
  macd?: number | null;          // MACD line
  macdSignal?: number | null;    // MACD signal line
  macdHist?: number | null;      // MACD histogram = macd − signal
  macdCross?: number | null;     // +1 bullish / −1 bearish / 0 no cross on this bar
  rsi?: number | null;           // Wilder RSI(14), 0..100
  // spot-vs-strike settlement model (detection-only rule fields)
  strikeUsd?: number | null;       // Kalshi strike (fallback: tracked window open)
  deltaSignedPct?: number | null;  // (spot − strike)/strike; + = above strike
  sigma1m?: number | null;         // realized 1-min return vol (fraction/√min)
  modelProb?: number | null;       // model P(up) under Kalshi's 60s-average settlement rule
  edgeNetCents?: number | null;    // best fee-adjusted model edge on either side (¢)
  settlePrints?: number;           // final-minute settlement prints already observed (0 outside it)
}

export interface Crypto15mSnapshot {
  fetchedAt: string;
  spotOk: boolean;
  spotSource: string;
  hoursOk?: boolean;
  constants: Crypto15mConstants;
  assets: Crypto15mAsset[];
}

export type Crypto15mStatusName =
  | 'dry_run' | 'submitted' | 'filled' | 'exiting'
  | 'exited' | 'settled' | 'canceled' | 'error';

export interface Crypto15mPosition {
  id: number;
  asset: string;
  series: string;
  ticker: string;
  side: 'up' | 'down' | '';
  direction: 'yes' | 'no' | '';
  strategy?: string;               // '' = directional; 'pair' = complement-accumulation leg
  runnerId?: string;               // Multi-Run: which runner opened this row ('' = default)
  targetContracts: number;
  filledContracts: number;
  entryLimitCents: number;
  avgEntryCents: number | null;
  costUsd: number;
  status: Crypto15mStatusName | string;
  exitReason: string | null;
  exitLimitCents: number | null;
  proceedsUsd: number | null;
  confidence: number;
  entryDeltaUsd: number | null;
  outcomeCorrect: number | null;
  settlementUsd: number | null;
  pnlUsd: number | null;
  resolved: boolean;
  dryRun: boolean;
  closeTime: string;
  kalshiEnv: BookEnv;
  createdAt: string;
  resolvedAt: string | null;
  error: string | null;
}

export interface Crypto15mStats {
  openCount: number;
  wins: number;
  losses: number;
  realizedPnlUsd: number;
  total: number;
}

// Multi-Run: one runner = an independent strategy trading its own coins in a
// given mode. Stored on TraderConfig.crypto15mRunners.
export type Crypto15mRunnerMode = 'paper' | 'live';

// One slot of a scheduled runner: run `config` during [startHour, endHour) UTC.
export interface Crypto15mScheduleSlot {
  startHour: number;
  endHour: number;
  name?: string;
  config: Partial<TraderConfig>;
}

export interface Crypto15mRunner {
  id: string;
  name: string;
  coins: string[] | null;          // null = all (unclaimed) assets
  mode: Crypto15mRunnerMode;
  enabled: boolean;
  config: Partial<TraderConfig>;   // crypto15m_* overrides layered over the base config
  schedule?: Crypto15mScheduleSlot[] | null;  // Coin Optimizer output: swaps config by UTC hour
  profileId?: string;              // UI-only: the profile this runner's config came from (Python ignores it)
}

// One entry in the imported Turbine strategy library, joined with our own
// backtest result. `config` is a crypto15m slice ready to drop into a runner.
export interface TurbineStrategy {
  name: string;
  asset: string | null;   // null = coin-agnostic (runs on all coins)
  archetype: string;
  turbine: { netPnl?: number; returnPct?: number; winPct?: number; sharpe?: number } | null;
  config: Partial<TraderConfig>;
  backtest: {
    netCentsPerContract: number | null;
    t: number | null;
    n: number | null;
    winRate: number | null;
    rankScore: number | null;
  } | null;
}

export interface TurbineLibrary {
  strategies: TurbineStrategy[];
  skipped: string[];
}

export interface CoinOptimizeAgg {
  n: number;
  wins: number;
  winRate: number | null;
  netCents: number;
  t: number | null;
  pnlUsd: number;
}

export interface CoinOptimizeSlot {
  bucket: string;      // "HH:00"
  start: number;
  end: number;
  winner: string | null;
  config: Partial<TraderConfig> | null;  // the winning strategy's config (to run it)
  train: CoinOptimizeAgg | null;
  holdout: CoinOptimizeAgg | null;
}

export interface CoinOptimizeResult {
  coin: string;
  granularityH: number;
  sinceDays: number;
  holdoutDays: number;
  strategiesSwept: number;
  schedule: CoinOptimizeSlot[];
  coinWinner: (CoinOptimizeAgg & { name: string; score: number }) | null;
  assembled: CoinOptimizeAgg;
  caveat: string;
}

// A runner + its live/measured results, as returned in Crypto15mStatus.runners.
export interface Crypto15mRunnerStatus {
  id: string;
  name: string;
  mode: Crypto15mRunnerMode;
  enabled: boolean;
  coins: string[];
  /** Its next entry would be a REAL order: enabled, mode live, AND the 15m
   *  master "Real orders (LIVE)" switch armed on a connected production
   *  account. A live runner with the master off is waiting, not live. */
  realOrders?: boolean;
  n: number;
  wins: number;
  losses: number;
  pnlUsd: number;
  openN: number;
}

export interface Crypto15mSizing {
  mode: 'fixed' | 'balance_pct';
  balancePct: number;
  maxLossPct: number;
  balanceUsd: number;
  estPriceCents: number;
  estContracts: number;
  estCostUsd: number;
  note: string;
}

export interface Crypto15mBacktest {
  n: number;
  wins: number;
  winRate: number;
  netEvCentsPerContract: number;
  totalPnlUsd: number;
  maxDrawdownUsd: number;
  contracts: number;
  windowsScanned: number;
  byAsset: Record<string, { n: number; wins: number; pnlUsd: number }>;
  equity: { at: string | null; value: number }[];
  byHourUtc: { hour: number; n: number; wins: number; pnlUsd: number }[];
  byDay: { day: string; n: number; wins: number; pnlUsd: number }[];
  trades: { ticker: string; asset: string; side: string; costCents: number; minsLeft: number | null; won: boolean; pnlUsd: number; at: string }[];
  caveats: string[];
}

// ───────── user strategy scripts (Scripts tab) ─────────────────────────

export interface UserScriptStats {
  n: number;        // total position rows (0-contract refusals excluded)
  open: number;
  wins: number;
  losses: number;
  pnlUsd: number;   // realized
}

export interface UserScript {
  id: string;
  name: string;
  description: string;
  code: string;
  enabled: boolean;
  trusted: boolean;   // full-Python mode (scary-confirmed)
  notes: string;
  lastError: string | null;
  lastErrorAt: string | null;
  createdAt: string;
  updatedAt: string;
  stats: UserScriptStats | null;
}

export interface ScriptValidation {
  ok: boolean;
  errors: string[];
  warnings: string[];
  name: string;
  description: string;
  hasHeader: boolean;
  ctxFields: string[];
}

// Structured script-API reference (rendered by the Scripts page docs panel;
// generated backend-side from the same sources as the AI context pack).
export interface ScriptApiDocs {
  contract: string;
  fields: { name: string; doc: string; backtestable: boolean }[];
  builtins: string[];
  rails: {
    maxEntryCents: number; maxContracts: number; maxOpen: number;
    dailyLossUsd: number; defaultOrderSize: number;
  };
  examples: { name: string; code: string }[];
}

// Same shape as a replay backtest plus the script run extras.
export interface ScriptBacktest extends Crypto15mBacktest {
  tStat?: number | null;
  scriptError?: string | null;
  scriptLogs?: string[];
  /** Present when the script has a decide_signal hook: the whale/momentum
   *  signal replay (follower economics), separate from the crypto result. */
  signalResult?: (Crypto15mBacktest & { tStat?: number | null; scriptError?: string | null }) | null;
}

export interface CollectionStats {
  c15: {
    windows: number; resolved: number; ticks: number;
    firstAt: string | null; lastAt: string | null;
    recent: { ticker: string; asset: string; favorite: string | null; favorite_price: number | null; up_won: number | null; resolved: number; close_time: string }[];
  };
  main: {
    whales: number; whalesResolved: number; alerts: number; alertsResolved: number;
    firstAt: string | null; lastAt: string | null;
    topCategories: { category: string; n: number }[];
    recent: { ticker: string; category: string; taker_side: string; price: number; dollar_value: number; outcome_correct: number | null; resolved: number; created_at: string }[];
  };
  collecting: { c15: boolean; main: boolean };
}

export interface PerpsWallet {
  env: string;
  settledUsd: number | null;        // total settled cash in the perps wallet
  availableUsd: number | null;      // free to trade (settled − margin locked)
  positionValueUsd: number | null;  // mark-to-market value of open positions
  restingMarginUsd: number | null;  // margin locked by resting orders
  maintenanceMarginUsd: number | null;
}

// Perps research recorder + strategy engine removed 2026-07-16 (strat-hunt:
// all mechanisms dead, re-check triggers cold) — only the farmer remains.
export interface PerpsStatus {
  wallet?: PerpsWallet | null;       // separate perps wallet; null until a good read
  farmer: PerpsFarmerStatus;
}

export interface PerpsFarmerStatus {
  enabled: boolean;
  running: boolean;
  halted: boolean;
  haltReason: string;
  lastError: string;
  /** All-time farm volume in this account scope; null when it couldn't be read (a dash, never $0). */
  lifetimeVolumeUsd?: number | null;
  /** Stop-for-good target (the one-time reward); 0 = off. */
  lifetimeTargetUsd?: number;
  rewardReached?: boolean;
  symbol: string;
  makerFeeBps: number | null;      // measured from real fills; null = not yet measured (assumes Tier-0)
  maxFeeBps: number;               // user's fee cap; 0 = gate off
  inventoryContracts: number;
  avgEntry: number | null;
  liveOrders: { side: string; price: number; contracts: number }[];
  today: {
    fills: number; volumeUsd: number; feesUsd: number;
    realizedUsd: number; netUsd: number; costBps: number;
  };
  maintenanceWindow: boolean;
}

/** One row of the Perps market browser (kalshi_perps_api.shape_market).
 *  Prices are dollars PER CONTRACT; every one is null unless Kalshi quoted it
 *  (Kalshi sends 0.0000 for "no price" — invariant 1). */
export interface PerpsMarketRow {
  ticker: string;
  title: string;
  assetClass: string;                 // Crypto | Equities | Metals | Indices | Energy | FX
  status: string | null;
  active: boolean;                    // listed active and not halted
  sessionOpen: boolean | null;        // trading-hours markets; null = no schedule given
  last: number | null;
  bid: number | null;
  ask: number | null;
  mid: number | null;
  indexPrice: number | null;          // reference (index) price, per contract
  indexAtMs: number | null;
  indexPerUnit: number | null;        // index / contract size ("BTC $59,612")
  markPrice: number | null;           // settlement mark
  markAtMs: number | null;
  liquidationMark: number | null;
  basisBps: number | null;            // (mid - index) / index, computed from Kalshi's own quotes
  contractSize: number | null;
  tickSize: number | null;
  minQty: number | null;
  volume24hUsd: number | null;
  openInterestUsd: number | null;
  takerLongShare: number | null;      // share of 24h taker volume that bought
  leverageLong: number | null;        // Kalshi's estimate at the smallest size bucket
  leverageShort: number | null;
  fundingRateBps: number | null;      // last FINALIZED rate (0 is real: deadband)
  fundingTime: string | null;
  fundingCapPct: number | null;
}

export interface PerpsMarketsView {
  asOf: number | null;                // ms, when Kalshi answered
  stale: boolean;                     // a refresh failed; this is the last good list
  source?: string;
  fundingAsOf: number | null;
  rows: PerpsMarketRow[];
  error?: string;
}

export interface PerpsPositionRow {
  ticker: string;
  subaccount: number;
  side: 'long' | 'short';
  contracts: number;
  entryPrice: number | null;
  markPrice: number | null;
  unrealizedPnlUsd: number | null;    // Kalshi's own mark-to-market
  feesUsd: number | null;
  isPortfolio: boolean;               // margined jointly: Kalshi reports no liq price / leverage
  marginUsedUsd: number | null;
  roePct: number | null;
  notionalUsd: number | null;
  maintenanceMarginUsd: number | null;
  leverage: number | null;
  liquidationPrice: number | null;    // Kalshi's estimate
  liqDistancePct: number | null;
  liqDistanceUsd: number | null;
  nearLiquidation: boolean;
  funding30dUsd: number | null;       // + received / - paid; null = read failed
}

export type PerpsRiskView =
  | { available: false; reason: string }
  | {
    available: true;
    asOf: number;
    positions: PerpsPositionRow[] | null;   // null = the positions read failed
    account: { accountLeverage: number | null; totalNotionalUsd: number | null; totalMaintenanceUsd: number | null } | null;
    fundingDays: number;
    liqWarnPct: number;
    errors: { positions: string | null; risk: string | null; funding: string | null };
  };

// Edge Health: rolling forward measurement of every strategy class the
// account has actually traded (built after the 2026-07 replay showed edges
// on this venue decay within months — continuous re-measurement or nothing).
export interface EdgeHealthWindow {
  n: number;
  wins: number;
  losses: number;
  winRate: number;
  netCentsPerContract: number;
  t: number | null;
  avgEntryCents: number;
  sinceLastLoss: number;
}

export interface EdgeHealthRow {
  strategy: string;                 // model_fm | model | rules | favorite | ...
  mode: 'paper' | 'live';
  w7: EdgeHealthWindow | null;
  w30: EdgeHealthWindow | null;
  w90: EdgeHealthWindow | null;
  verdict: string;                  // plain-words honest status
}

export interface EdgeHealth {
  rows: EdgeHealthRow[];
  calibration: { ok: boolean; rate: number | null; n: number | null; lb: number | null };
  note: string;
}

export interface TradingGate {
  id: string;
  label: string;
  state: 'ok' | 'blocked' | 'off';
  reason: string;
}

export interface TradingStatus {
  main: TradingGate[];
  mainFilterCounts: Record<string, number>;
  mainCandidates: number;
  mainPlaced: number;
  c15: {
    enabled: boolean;
    live: boolean;
    authed: boolean;
    env: string;
    blockReasons: Record<string, string>;
    takeProfitHalted?: boolean;
  };
}

export interface Crypto15mStatus {
  byStrategy?: { strategy: string; n: number; wins: number; losses: number; pnl_usd: number; fees_usd: number }[];
  runners?: Crypto15mRunnerStatus[];
  modelCalibration?: { ok: boolean; n: number; rate: number | null; lb: number | null };
  enabled: boolean;
  /** Some runner would place a REAL order right now (not merely armed). */
  live: boolean;
  /** How many runners would (the implicit default runner counts as one). */
  liveRunners?: number;
  liveArmed: boolean;
  liveSupported: boolean;
  authed: boolean;
  orderSize: number;
  maxConcurrent: number;
  takeProfitCents: number;          // per-bet take-profit price (¢); 0 = off
  sessionTakeProfitUsd: number;     // session take-profit target ($); 0 = off
  sessionPnlUsd: number;            // realized 15m P&L since the backend started
  takeProfitHalted: boolean;        // new entries halted because the session target was reached
  sizing: Crypto15mSizing;
  /** Whether the exchange shard hosting the 15m crypto markets actually holds
   *  any collateral. Kalshi allocates it per shard, so an account with
   *  everything on the general shard is refused with an opaque
   *  `user_not_found`. Every field is null when unknown; `starved` is true
   *  only on an affirmative zero. */
  shardFunding?: {
    index: number | null;
    name: string | null;
    cashUsd: number | null;
    starved: boolean;
    known: boolean;
    /** Upper bounds, not estimates: a contract costs at most 99c. */
    perEntryMaxUsd: number;
    allOpenMaxUsd: number;
    /** Carries the index so a transfer can be addressed without mapping a
     *  display name back to one. */
    shards: { index: number; name: string; cashUsd: number }[];
    transferUrl: string;
  };
  env: BookEnv;
  /** The app is in Paper mode: every runner trades the paper simulation. */
  paperAccount?: boolean;
  stats: Crypto15mStats;
  open: Crypto15mPosition[];
  recent: Crypto15mPosition[];
}


export interface KryptApi {
  app: {
    version: () => Promise<string>;
    openExternal: (url: string) => Promise<void>;
    /** Opens the app's own data folder. Takes no path, on purpose. */
    openUserDataFolder: () => Promise<void>;
    getUserDataPath: () => Promise<string>;
    /** Really quits (closing the window only hides it to the tray). */
    quit: () => Promise<ActionResult>;
    getReferralUrl: () => Promise<string>;
    factoryReset: () => Promise<ActionResult<{ deleted: Record<string, number> }>>;
    onDataReset: (cb: (payload: unknown) => void) => () => void;
    /** Main asks the window to show a page (the tray's Live "Resume" opens
     *  the Dashboard rather than arming real-money trading unasked). */
    onNavigate?: (cb: (page: string) => void) => () => void;
  };
  state: {
    get: () => Promise<AppState>;
    onChange: (cb: (state: AppState) => void) => () => void;
    setStartMinimized: (v: boolean) => Promise<ActionResult>;
    setStartWithWindows: (v: boolean) => Promise<ActionResult>;
    setEnableDiscordRpc: (v: boolean) => Promise<ActionResult>;
    acceptDisclaimer: () => Promise<ActionResult>;
    /** Records the current ONBOARDING_REVISION as seen (main picks the value). */
    markOnboardingSeen: () => Promise<ActionResult>;
  };
  config: {
    get: () => Promise<TraderConfig>;
    update: (patch: Partial<TraderConfig>) => Promise<TraderConfig>;
    reset: () => Promise<TraderConfig>;
  };
  profiles: {
    list: () => Promise<Profile[]>;
    save: (name: string, description?: string, kind?: ProfileKind) => Promise<ActionResult<Profile>>;
    apply: (id: string) => Promise<ActionResult<TraderConfig>>;
    rename: (id: string, name: string) => Promise<ActionResult>;
    update: (id: string) => Promise<ActionResult<Profile>>;
    delete: (id: string) => Promise<ActionResult>;
    duplicate: (id: string) => Promise<ActionResult<Profile>>;
    export: (id: string) => Promise<ActionResult<string>>;
    import: (json: string) => Promise<ActionResult<Profile>>;
  };
  credentials: {
    status: () => Promise<CredentialsState>;
    statusAll: () => Promise<CredentialsStatusAll>;
    save: (input: CredentialsInput) => Promise<ActionResult>;
    test: () => Promise<CredentialsTestResult>;
    clear: () => Promise<ActionResult>;
    onChanged: (cb: (payload: unknown) => void) => () => void;
  };
  /** The paper account: real prices, imaginary money. */
  paper: {
    status: () => Promise<PaperStatus | null>;
    /** Start the paper book over at the bankroll. Confirm in-app first. */
    reset: () => Promise<ActionResult>;
  };
  backend: {
    info: () => Promise<BackendInfo>;
    start: () => Promise<ActionResult>;
    stop: () => Promise<ActionResult>;
    restart: () => Promise<ActionResult>;
    onInfo: (cb: (info: BackendInfo) => void) => () => void;
    runOnce: (
      action:
        | 'syncMarkets'
        | 'pollOrders'
        | 'resolveAll'
        | 'reconcilePositions'
        | 'recomputePnl'
        | 'reconcileFills'
        | 'auditPnl'
    ) => Promise<ActionResult<{ summary: string }>>;
  };
  trading: {
    setEnabled: (enabled: boolean) => Promise<ActionResult>;
    /** Every engine off (shared/stopAll.ts); not ok when the backend never confirmed it. */
    stopAll: () => Promise<ActionResult>;
    cancelAllOpen: () => Promise<ActionResult<{ canceled: number }>>;
    status: () => Promise<TradingStatus | null>;
    collection: () => Promise<CollectionStats | null>;
    exportData: () => Promise<{ dir: string; files: string[] } | null>;
    flatten: () => Promise<ActionResult<{ closed: number }>>;
  };
  data: {
    /** null = unknown (the backend is not running). Never a snapshot of zeros. */
    account: () => Promise<AccountSnapshot | null>;
    pnlSeries: (sinceHours?: number) => Promise<PnlPoint[]>;
    positions: (filter?: PositionFilter) => Promise<BotPosition[]>;
    signals: (filter?: SignalFilter) => Promise<SignalRow[]>;
    scannerStats: () => Promise<ScannerStats>;
    botRuns: (env?: BookEnv | null, limit?: number) => Promise<BotRunsResponse>;
    onAccount: (cb: (snap: AccountSnapshot) => void) => () => void;
    onPosition: (cb: (pos: BotPosition) => void) => () => void;
    onSignal: (cb: (sig: SignalRow) => void) => () => void;
  };
  crypto15m: {
    snapshot: () => Promise<Crypto15mSnapshot>;
    status: () => Promise<Crypto15mStatus>;
    edgeHealth: () => Promise<EdgeHealth | null>;
    backtest: (args?: { sinceDays?: number; config?: Partial<TraderConfig> }) => Promise<Crypto15mBacktest | null>;
    backtestMain: (args?: { sinceDays?: number; config?: Partial<TraderConfig> }) => Promise<Crypto15mBacktest | null>;
    history: (args?: { limit?: number; includePaper?: boolean }) => Promise<{ rows: Crypto15mPosition[] } | null>;
  };
  scripts: {
    list: () => Promise<{ scripts: UserScript[] }>;
    save: (s: { id?: string; name?: string; description?: string; code: string; notes?: string }) =>
      Promise<{ script: UserScript; errors: string[]; warnings: string[] }>;
    delete: (id: string) => Promise<{ ok: boolean }>;
    setEnabled: (id: string, enabled: boolean) => Promise<{ script: UserScript }>;
    setTrusted: (id: string, trusted: boolean) => Promise<{ script: UserScript }>;
    validate: (code: string, trusted?: boolean) => Promise<ScriptValidation>;
    backtest: (args: { id?: string; code?: string; sinceDays?: number; config?: Record<string, unknown> }) =>
      Promise<ScriptBacktest | null>;
    contextPack: () => Promise<{ text: string }>;
    /** Structured API reference for the in-app docs panel. */
    docs: () => Promise<ScriptApiDocs>;
    /** Save the context pack as a .txt via the OS save dialog. */
    exportPack: () => Promise<ActionResult<string>>;
    /** Backend pushed a script status change (auto-disable + why). */
    onStatus: (cb: (d: { id: string; enabled: boolean; lastError?: string }) => void) => () => void;
    /** Batched log() lines from a running script. */
    onLog: (cb: (d: { id: string; lines: string[] }) => void) => () => void;
  };
  turbine: {
    library: (args?: { rerun?: boolean; days?: number }) => Promise<TurbineLibrary | null>;
    optimize: (args: { coin: string; granularityH?: number; sinceDays?: number; minTrades?: number; minTradesCoin?: number; holdout?: string; strategyNames?: string[] }) => Promise<CoinOptimizeResult | null>;
  };
  perps: {
    status: () => Promise<PerpsStatus | null>;
    farmFlatten: () => Promise<{ inventoryCc: number } | null>;
    /** Every margin market, public data (works in Paper). null = backend down. */
    markets?: () => Promise<PerpsMarketsView | null>;
    /** Live-only positions & risk; in Paper `{ available: false, reason }`. */
    risk?: () => Promise<PerpsRiskView | null>;
  };
  kalshi: {
    marketUrl: (args: { eventTicker?: string; ticker?: string; env?: string }) =>
      Promise<{ url: string }>;
  };
  /** The manual terminal. Defined in `shared/market.ts` — a separate contract
   *  from the engine's, because it describes ANY market rather than only the
   *  ones a scanner watched. */
  terminal: TerminalApi;
  logs: {
    tail: (limit?: number) => Promise<LogEntry[]>;
    onAppend: (cb: (entry: LogEntry) => void) => () => void;
    clear: () => Promise<ActionResult>;
    openFolder: () => Promise<void>;
    /** Copy a paste-safe report (versions, backend state, behavioural config,
     *  log tail) to the clipboard for a bug report. Secrets are excluded by
     *  allowlist, not by denylist. */
    diagnostics: (args?: { lines?: number }) =>
      Promise<ActionResult<{ chars: number }>>;
  };
  window: {
    minimize: () => void;
    maximize: () => void;
    close: () => void;
    isMaximized: () => Promise<boolean>;
    onMaximizeChange: (cb: (max: boolean) => void) => () => void;
    /** Shown and not minimized. backgroundThrottling is off, so the page's
     *  own visibilityState never changes: main is the only one who knows. */
    isVisible: () => Promise<boolean>;
    onVisibility: (cb: (visible: boolean) => void) => () => void;
  };
}

export interface PositionFilter {
  status?: BotPosition['status'][];
  resolved?: boolean | null;
  signalSource?: SignalSource | null;
  limit?: number;
  /** Which book: one of them, or 'all'. Absent = the book in force now (the
   *  backend's default). Rows carry `kalshiEnv`, so callers filter again. */
  env?: BookEnv | 'all' | null;
}

export interface SignalFilter {
  source?: SignalSource | null;
  minConfidence?: number;
  minEdge?: number;
  resolved?: boolean | null;
  limit?: number;
}

declare global {
  interface Window {
    krypt: KryptApi;
  }
}
