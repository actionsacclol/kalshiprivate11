/**
 * The TERMINAL contract.
 *
 * Deliberately separate from `shared/types.ts`, which is the ENGINE contract:
 * a `BotPosition` only exists for a market the bot itself traded, and a
 * `SignalRow` only exists for a market a scanner watched. The terminal has to
 * describe ANY Kalshi market the user names, assembled on demand from whatever
 * sources answered — so it gets its own row shapes rather than growing a second
 * half of half-populated fields onto the engine's.
 *
 * ── The one rule ──────────────────────────────────────────────────────────
 * A value nobody could produce is `null`. It renders as an em dash. It is
 * NEVER coerced to 0, to a default, or to a "safe" assumption.
 *
 * That matters more here than anywhere else in the app, because Kalshi's REST
 * shapes are full of zeros that mean "absent":
 *   * `yes_bid: 0`    → there is NO bid. Prices live in 1..99; 0 is not a price.
 *   * `last_price: 0` → the market has NEVER traded, not "it trades at zero".
 *   * a missing `volume` field → unknown, whereas `volume: 0` is a real zero
 *     (it is a count, and a market genuinely can have traded nothing).
 * Every parser in `python/terminal.py` applies that distinction; every field
 * below that can be absent is typed `| null` so the compiler keeps us honest.
 */

import type { KalshiEnv } from './types';

/** Where a specific number on a row actually came from. Carried per field so
 *  the UI can say "this price is our own websocket tape, that one is a 40s-old
 *  REST read" instead of asking the user to trust an unattributed number. */
export type DataSource =
  | 'kalshi-ws'      // our own websocket feed, timestamped when WE received it
  | 'kalshi-rest'    // a signed/public REST read, this request
  | 'kalshi-cache'   // a REST read served from the TTL cache (age reported)
  | 'local-db'       // our own recorded history
  | 'derived';       // computed here from other fields on this row

/** Fields that carry provenance. Keep in sync with `SOURCED_FIELDS` in
 *  `python/terminal.py` — a test pins the two lists together. */
export type SourcedField =
  | 'yesBid' | 'yesAsk' | 'lastPrice' | 'volume' | 'volume24h'
  | 'openInterest' | 'liquidity' | 'status';

export type MarketSideName = 'yes' | 'no';
export type OrderAction = 'buy' | 'sell';

/** One market, assembled from every source that answered. This is the row
 *  shape every terminal screen renders — Discover, the market page, the
 *  watchlist, the ticket header. */
export interface MarketSummary {
  ticker: string;
  eventTicker: string | null;
  seriesTicker: string | null;
  title: string;
  /** Kalshi's "what YES means" line, e.g. "Above $110,000". Often absent on
   *  single-outcome markets — absent, not empty. */
  yesSubTitle: string | null;
  category: string | null;
  status: string | null;

  openTime: string | null;
  closeTime: string | null;
  expirationTime: string | null;

  /** Cents, 1..99. `null` means the book side is EMPTY, which is a different
   *  fact from "the price is low" and must never render as 0¢. */
  yesBid: number | null;
  yesAsk: number | null;
  noBid: number | null;
  noAsk: number | null;
  /** Contracts resting at the top of each side. `null` when Kalshi reported
   *  none — which is not the same as a size of zero at a price that exists. */
  yesBidSize: number | null;
  yesAskSize: number | null;
  /** `null` until the market has traded at least once. */
  lastPrice: number | null;
  previousPrice: number | null;
  /** Both sides required; `null` when either is missing (a one-sided book has
   *  no spread, it has an unknown one). */
  spreadCents: number | null;
  midCents: number | null;

  volume: number | null;
  volume24h: number | null;
  openInterest: number | null;
  liquidityUsd: number | null;

  /** Settled markets only. */
  result: string | null;
  settlementValue: number | null;
  canCloseEarly: boolean | null;

  /** Minutes from now until close. Negative once closed; `null` when Kalshi
   *  gave us no close time. */
  minutesToClose: number | null;
  /** Which Kalshi matching engine hosts this market. Since August 2026 there
   *  are several (0 general, 1 combos, 2 crypto, 3 tennis & baseball) and
   *  collateral is held PER SHARD — so a funded account can still be unable to
   *  trade a market whose shard holds nothing. */
  exchangeIndex: number | null;

  sources: Partial<Record<SourcedField, DataSource>>;
  /** When WE assembled this row (not when Kalshi generated it). */
  observedAt: string;
}

// ── Discover ────────────────────────────────────────────────────────────────

export type DiscoverColumn =
  | 'trending'    // most 24h volume
  | 'closing'     // closing soonest (still open, still quoted)
  | 'new'         // most recently opened
  | 'volume'      // biggest lifetime volume
  | 'watchlist';

/** Narrowing applied BEFORE the ranking, so a limit returns rows that match
 *  rather than ranked rows of which a few survive. */
export interface DiscoverFilters {
  /** Categorical: an unknown category is not a member of a set you named, so
   *  those rows are excluded outright. */
  categories?: string[];
  /** Numeric: a row whose value has not arrived is SKIPPED and counted, not
   *  treated as a zero and ranked last. */
  minPriceCents?: number;
  maxPriceCents?: number;
  minVolume?: number;
  maxHoursToClose?: number;
}

export interface DiscoverResult {
  column: DiscoverColumn | 'search';
  rows: MarketSummary[];
  /** Categories present in the current sweep, for the filter UI. Absent on the
   *  columns that do not come from the sweep. */
  categories?: string[];
  /** How many open markets the ranking actually considered. Reported because a
   *  ranking over a truncated sweep is a different claim from a ranking over
   *  everything, and the UI says which one it is. */
  scanned: number | null;
  truncated: boolean;
  /** Human-readable caveat, or `null` when there is nothing to caveat. */
  note: string | null;
  fetchedAt: string;
  /** Age of the underlying market sweep in seconds (TTL cache). */
  ageSec: number | null;
}

// ── Order book ──────────────────────────────────────────────────────────────

export interface BookLevel {
  priceCents: number;
  contracts: number;
  /** Contracts at this level and every better one. */
  cumulative: number;
}

export interface OrderBookSnapshot {
  ticker: string;
  /** Resting BIDS for YES, best (highest) first. */
  yes: BookLevel[];
  /** Resting BIDS for NO, best (highest) first. A YES ask is a NO bid
   *  mirrored: yesAsk = 100 − bestNoBid. */
  no: BookLevel[];
  yesBid: number | null;
  yesAsk: number | null;
  spreadCents: number | null;
  midCents: number | null;
  yesDepthContracts: number | null;
  noDepthContracts: number | null;
  source: DataSource;
  observedAt: string;
  /** True when the websocket book was dropped (seq gap) and this is a REST
   *  fallback, or when the snapshot is older than the freshness budget. */
  stale: boolean;
  note: string | null;
}

// ── Probability history ─────────────────────────────────────────────────────

/** Minutes per period, per Kalshi's `period_interval`. */
export type CandleInterval = 1 | 60 | 1440;

/** One period. A period in which nothing traded yields `null` trade prices —
 *  it is NOT dropped (that would compress the time axis and hide the gap) and
 *  NOT forward-filled (that would invent a print that never happened). The
 *  quote fields can still be present in a no-trade period, which is exactly
 *  why they are separate fields. */
export interface MarketCandle {
  /** Period END, unix seconds. */
  ts: number;
  open: number | null;
  high: number | null;
  low: number | null;
  close: number | null;
  mean: number | null;
  yesBidClose: number | null;
  yesAskClose: number | null;
  volume: number | null;
  openInterest: number | null;
}

export interface CandleSeries {
  ticker: string;
  intervalMin: CandleInterval;
  candles: MarketCandle[];
  /** Periods in range that contained no trade at all. Surfaced so the chart can
   *  say "34 of 180 minutes had no trades" rather than looking continuous. */
  emptyPeriods: number;
  startTs: number;
  endTs: number;
  source: DataSource;
  note: string | null;
}

// ── Tape ────────────────────────────────────────────────────────────────────

export interface TapeTrade {
  tradeId: string;
  ticker: string;
  /** Which side the TAKER lifted — the aggressor. */
  takerSide: MarketSideName | null;
  yesPrice: number | null;
  noPrice: number | null;
  contracts: number | null;
  notionalUsd: number | null;
  /** Kalshi's timestamp. */
  createdAt: string | null;
  /** When OUR feed saw it. Present only for websocket prints — that local
   *  stamp is the thing no hosted competitor can show. */
  observedAt: string | null;
  /** Privately negotiated away from the public book, then printed. A real
   *  trade, but NOT somebody lifting the offer — which is what every other
   *  row here means. Shown and labelled rather than mixed in silently. */
  isBlockTrade: boolean;
  source: DataSource;
}

export interface TapeResult {
  ticker: string;
  trades: TapeTrade[];
  source: DataSource;
  note: string | null;
  fetchedAt: string;
}

// ── Resolution risk ─────────────────────────────────────────────────────────

export type RiskVerdict = 'pass' | 'warn' | 'fail' | 'unknown';

export interface RiskCheck {
  id: string;
  label: string;
  verdict: RiskVerdict;
  /** What we found — or, when `unknown`, WHY we could not tell and what would
   *  fix it. "No holder data" is useless; "the series record names no
   *  settlement source" is a product. */
  detail: string;
}

/**
 * The prediction-market analogue of a crypto rug-risk panel: not "will the
 * price go down" but "will this settle the way the wording implies".
 *
 * The score is an average over the checks that ACTUALLY RESOLVED, and says so.
 * Below the minimum it refuses to print a score at all rather than average two
 * data points into a confident-looking number.
 */
export interface ResolutionRisk {
  ticker: string;
  checks: RiskCheck[];
  resolvedCount: number;
  totalCount: number;
  /** 0..100, or `null` when too few checks resolved. */
  score: number | null;
  scoreNote: string;
  settlementSources: { name: string; url: string | null }[] | null;
  rulesPrimary: string | null;
  rulesSecondary: string | null;
  closeTime: string | null;
  expirationTime: string | null;
  settlementTimerSeconds: number | null;
  canCloseEarly: boolean | null;
  /** Kalshi is a CFTC-regulated US exchange. Stated per market rather than
   *  implied by the app's chrome — venue rules are not decoration. */
  venue: 'kalshi';
  venueNote: string;
}

// ── The market page payload ─────────────────────────────────────────────────

export interface MarketDetail {
  market: MarketSummary;
  event: {
    eventTicker: string;
    title: string | null;
    subTitle: string | null;
    category: string | null;
    /** Sibling markets in the same event, so the user can see the whole
     *  distribution rather than one leg of it. */
    siblings: MarketSummary[];
  } | null;
  series: {
    seriesTicker: string;
    title: string | null;
    frequency: string | null;
    contractUrl: string | null;
  } | null;
  risk: ResolutionRisk;
  book: OrderBookSnapshot | null;
  /** Our own live position in this exact market, if any. */
  position: TerminalPosition | null;
  restingOrders: RestingOrder[];
  /** How far the market record's quote had moved from the order book's by the
   *  time both reads landed. `null` when they agreed or one was missing.
   *  Non-trivial values mean the market is moving faster than a page load —
   *  which is a fact worth stating, not one to smooth over. */
  quoteDriftCents: number | null;
  fetchedAt: string;
  /** Panels that failed independently. The page renders progressively; a dead
   *  order book must not hold the rest of the page shut. */
  errors: { panel: string; message: string }[];
}

// ── Track ───────────────────────────────────────────────────────────────────

export interface TerminalPosition {
  ticker: string;
  title: string | null;
  eventTicker: string | null;
  side: MarketSideName;
  contracts: number;
  /**
   * Average cost per contract in cents, RECONCILED against Kalshi's own fills
   * ledger — not against what we asked to pay. `null` when the fills that built
   * this position could not be read (a position opened outside the app, a
   * fills page that 429'd). A null here is never break-even; it is unknown, and
   * every figure derived from it is null too.
   *
   * Convention: AVERAGE cost, not FIFO — that is what "I'm up on this" means to
   * a trader, and the UI says so rather than leaving it to be guessed.
   */
  avgCostCents: number | null;
  costBasisUsd: number | null;
  feesPaidUsd: number | null;
  markCents: number | null;
  marketValueUsd: number | null;
  unrealizedUsd: number | null;
  realizedUsd: number | null;
  reconciled: boolean;
  /** Why it is unreconciled, when it is. */
  reconcileNote: string | null;
  closeTime: string | null;
  status: string | null;
}

export interface TerminalPortfolio {
  positions: TerminalPosition[];
  /** Unreconciled rows are EXCLUDED from every total below and counted here, so
   *  the header can warn instead of quietly under-reporting. */
  unreconciledCount: number;
  totalCostBasisUsd: number | null;
  totalMarketValueUsd: number | null;
  totalUnrealizedUsd: number | null;
  totalRealizedUsd: number | null;
  cashUsd: number | null;
  /** Cash per exchange shard, keyed by index. Kalshi's own `balance` field is
   *  scoped to one shard; this is where the money actually is. */
  shardCash: Record<string, { name: string; cashUsd: number }>;
  /** Kalshi's exchange-balances page for the ACTIVE environment — where a
   *  user moves collateral between shards. Sent by the backend so a demo
   *  user is never pointed at kalshi.com. */
  shardTransferUrl: string;
  env: KalshiEnv;
  fetchedAt: string;
  note: string | null;
}

export interface RestingOrder {
  orderId: string;
  clientOrderId: string | null;
  ticker: string;
  title: string | null;
  side: MarketSideName;
  action: OrderAction;
  priceCents: number | null;
  count: number | null;
  remaining: number | null;
  status: string;
  createdAt: string | null;
  /** Placed from this terminal (recognised by our client-order-id prefix).
   *  Orders the bot placed, or that came from the Kalshi web app, are still
   *  listed — flagged, not hidden. */
  manual: boolean;
}

// ── Act ─────────────────────────────────────────────────────────────────────

export interface TicketRequest {
  ticker: string;
  side: MarketSideName;
  action: OrderAction;
  count: number;
  priceCents: number;
}

/** Priced entirely in the python backend — the renderer never computes what an
 *  order costs and then sends the number back. */
export interface TicketPreview extends TicketRequest {
  costUsd: number | null;
  feeUsd: number | null;
  totalUsd: number | null;
  maxPayoutUsd: number | null;
  maxProfitUsd: number | null;
  maxLossUsd: number | null;
  /** The win rate at which this trade breaks even after fees, 0..1. The most
   *  useful single number on a prediction-market ticket. */
  breakevenProb: number | null;
  /** Best resting price on the side being taken, for reference. */
  restingBestCents: number | null;
  marketableNow: boolean | null;
  /** Non-blocking cautions. */
  warnings: string[];
  /** Hard stops — the ticket cannot be submitted while any exist. */
  blockers: string[];
}

export interface TicketResult {
  ok: boolean;
  message: string;
  orderId: string | null;
  clientOrderId: string;
  status: string | null;
  filledContracts: number | null;
  avgFillCents: number | null;
  feesUsd: number | null;
  /** True when the numbers above came back from Kalshi's fills ledger rather
   *  than from what we asked for. An unreconciled fill is recorded, excluded
   *  from portfolio figures, and counted in the warning strip. */
  reconciled: boolean;
}

/** One hand-placed trade, as recorded in the local ledger. */
export interface ManualTrade {
  id: number;
  ticker: string;
  title: string | null;
  side: MarketSideName;
  contracts: number;
  avgCostCents: number | null;
  costUsd: number | null;
  feesUsd: number | null;
  status: string | null;
  resolved: boolean;
  /** `null` while the market is still open — an undecided trade has no
   *  outcome, which is a different thing from having lost. */
  outcomeCorrect: boolean | null;
  pnlUsd: number | null;
  settlementUsd: number | null;
  /** Sold out before settlement: it has a P&L but no yes/no outcome, so it is
   *  counted in the totals and excluded from calibration. */
  closedEarly: boolean;
  createdAt: string | null;
  resolvedAt: string | null;
}

/** One decile of entry price. */
export interface CalibrationBucket {
  loCents: number;
  hiCents: number;
  trades: number;
  wins: number;
  /** `null` under the minimum sample — a hit rate from three trades renders
   *  identically to one from three hundred, so it is not printed at all. */
  hitRate: number | null;
  /** What the market said the odds were, averaged over the trades in the
   *  bucket. Perfect calibration is hitRate === impliedRate. */
  impliedRate: number | null;
  note: string | null;
}

/**
 * The Track screen's real question: how did I do?
 *
 * Prediction markets settle to exactly 0 or 1, so realised P&L is exact and
 * calibration is arithmetic rather than a model — this is the one measurement
 * a prediction-market terminal can make that a crypto one cannot.
 */
export interface ManualHistory {
  env: KalshiEnv;
  trades: ManualTrade[];
  closedCount: number;
  openCount: number;
  wins: number;
  losses: number;
  winRate: number | null;
  realizedUsd: number | null;
  feesUsd: number | null;
  buckets: CalibrationBucket[];
  calibratableCount: number;
  minTradesPerBucket: number;
  fetchedAt: string;
  note: string | null;
}

// ── Standing instructions ───────────────────────────────────────────────────

export type RuleKind = 'stop' | 'take' | 'alert';

/**
 * A sentence the user wrote down for the terminal to act on later.
 *
 * This is the only thing in the app that acts without a click at the moment it
 * acts — and that is the entire point of a stop loss, so it is not a
 * contradiction with "the user decides". What keeps it honest: nothing creates
 * one except an explicit instruction, every armed rule is listed and
 * cancellable on one page, firing one runs the same rails as selling by hand,
 * and a rule never fires on a price nobody could produce.
 *
 * Thresholds are PROBABILITY POINTS, not percent-of-cost. On an instrument that
 * already is a probability, "below 30¢" is the sentence people actually mean.
 */
export interface TerminalRule {
  id: number;
  kind: RuleKind;
  ticker: string;
  title: string | null;
  side: MarketSideName;
  thresholdCents: number | null;
  direction: 'below' | 'above';
  /** Exits only. `null` = the whole position. */
  contracts: number | null;
  /** `firing` is transient: the rule has been claimed and its order is in
   *  flight. It cannot be cancelled in that window — the claim is what makes a
   *  cancel land deterministically rather than racing the order. */
  status: 'armed' | 'firing' | 'triggered' | 'cancelled' | 'error';
  note: string | null;
  lastError: string | null;
  lastCheckedAt: string | null;
  /** What the rule last actually saw. `null` means it could not be evaluated —
   *  shown so an armed rule that is quietly unevaluable (no bid to sell into)
   *  looks unevaluable, instead of looking armed and healthy right up until it
   *  fails to save you. */
  lastPriceCents: number | null;
  lastPriceSource: string | null;
  /** Consecutive checks with no usable price. Resets the moment one arrives. */
  unevaluableCount: number;
  triggeredAt: string | null;
  triggeredOrderId: string | null;
  createdAt: string | null;
}

export interface RuleList {
  rules: TerminalRule[];
  armedCount: number;
  env: KalshiEnv;
  fetchedAt: string;
}

export interface RuleRequest {
  kind: RuleKind;
  ticker: string;
  side: MarketSideName;
  thresholdCents: number;
  direction?: 'below' | 'above';
  contracts?: number | null;
  note?: string;
}

// ── Our own microstructure ──────────────────────────────────────────────────

export interface MicroSample {
  /** Unix seconds, stamped by OUR clock when the sample was taken. */
  ts: number;
  bid: number | null;
  ask: number | null;
  bidSize: number | null;
  askSize: number | null;
}

/**
 * The one dataset here a competitor reading the same public API cannot
 * reproduce: our own socket's view of the top of book, sampled on our clock.
 *
 * Kalshi's candles are available to everyone. What the chart cannot tell you is
 * whether the 1¢ spread you are looking at is a real resting market or a
 * flicker — and that is the difference between a price you can trade and a
 * price you can only look at.
 */
export interface Microstructure {
  ticker: string;
  samples: MicroSample[];
  sampleCount: number;
  windowSec: number | null;
  /** Fraction of samples where BOTH sides were quoted. */
  twoSidedPct: number | null;
  medianSpreadCents: number | null;
  p90SpreadCents: number | null;
  bestSpreadCents: number | null;
  /** Mean seconds the best bid/ask pair went unchanged. */
  quoteLifetimeSec: number | null;
  probeCents: number | null;
  /** How often, over the recorded window, a buy at `probeCents` would have been
   *  immediately marketable. A measurement of the past window — explicitly NOT
   *  a fill-probability model. */
  probeFillablePct: number | null;
  note: string | null;
}

// ── Privacy ─────────────────────────────────────────────────────────────────

export interface HostReport {
  host: string;
  purpose: string;
  when: string;
  sends: string;
  required: boolean;
  /** How to stop this host being contacted, for the optional ones. */
  optional_off: string | null;
  /** Calls this session, or null when NOTHING counts this host. Only the
   *  Kalshi and Polymarket clients report their calls, so a catalogued host
   *  contacted by another module has no measurement at all — and rendering
   *  that as 0 states a fact no source produced. */
  calls: number | null;
  errors: number | null;
  lastMs: number | null;
  avgMs: number | null;
  lastAt: string | null;
  lastError: string | null;
}

export interface NetworkReport {
  hosts: HostReport[];
  /** Hosts that were called but are not in the catalogue. Should always be
   *  empty; if it is not, the panel is out of date and says so rather than
   *  under-reporting. */
  unlisted: { host: string; calls: number; errors: number }[];
  totalCalls: number;
  websocket: {
    enabled: boolean;
    connected: boolean;
    env: string | null;
    subscribedBooks: number | null;
    lastMsgAgeSec: number | null;
  };
  fetchedAt: string;
  note: string;
}

// ── Cross-venue ─────────────────────────────────────────────────────────────

/** One Polymarket market, read-only. Prices are converted to cents so they sit
 *  beside Kalshi's, but everything else stays in Polymarket's own terms. */
export interface PolyMarket {
  conditionId: string;
  slug: string | null;
  question: string;
  endDate: string | null;
  yesBid: number | null;
  yesAsk: number | null;
  spreadCents: number | null;
  midCents: number | null;
  /** Gamma's `outcomePrices` midpoint — NOT a price you can trade at, which is
   *  why it is kept apart from the quotes. */
  lastPrice: number | null;
  volume24h: number | null;
  liquidityUsd: number | null;
  acceptingOrders: boolean;
  negRisk: boolean;
  url: string;
  observedAt: string;
}

/** Two venues' prices, side by side. Note what is NOT here: no `edge`, no
 *  `arb`. The two contracts settle by different mechanisms and can disagree at
 *  expiry, so a price difference is a price difference. */
export interface VenueComparison {
  kalshiBid: number | null;
  kalshiAsk: number | null;
  kalshiMid: number | null;
  polyBid: number | null;
  polyAsk: number | null;
  polyMid: number | null;
  differenceCents: number | null;
  /** Compared ask-to-ask: a bid on one venue against an ask on the other is
   *  not a comparison, it is a spread with extra steps. */
  cheaperToBuyYes: 'kalshi' | 'polymarket' | 'neither' | null;
  askDifferenceCents: number | null;
}

export interface CrossVenueMatch {
  confidence: number;
  /** Only a confident pair is priced. Below that the candidate is shown with
   *  its reasons so the user can judge it — the damage is done by a confident
   *  number on a pair nobody checked. */
  confident: boolean;
  reasons: string[];
  market: PolyMarket;
  comparison: VenueComparison | null;
}

export interface CrossVenueResult {
  ticker: string;
  available: boolean;
  /** Polymarket region-blocks some users. Said plainly, so an empty panel is
   *  never mistaken for "no equivalent market exists". */
  geoblocked: boolean;
  matches: CrossVenueMatch[];
  scanned: number | null;
  /** Age of the POLYMARKET side, in seconds. The Kalshi quote is read live on
   *  every call but the Polymarket sweep is cached, so the two sides of a
   *  comparison are not contemporaneous — and a panel that says one venue is
   *  "currently" cheaper has to show how old that claim is. */
  polymarketAgeSec: number | null;
  /** When our feed last saw the Kalshi side. */
  kalshiObservedAt: string | null;
  note: string | null;
  venueNote: string;
  fetchedAt: string;
}

// ── Remote control ──────────────────────────────────────────────────────────

export interface RemoteBotStatus {
  configured: boolean;
  running: boolean;
  connected: boolean;
  botName: string | null;
  lastError: string | null;
  lastMessageAt: number | null;
  enabled: boolean;
  hasToken: boolean;
}

export interface RemoteDiscordStatus extends RemoteBotStatus {
  userId: string;
  /** Discord's MESSAGE CONTENT is a privileged intent the user enables on
   *  their own bot. Without it every message arrives empty, which looks
   *  exactly like a bot that is ignoring you — so it is surfaced. */
  sawMessageContent: boolean;
}

export interface RemoteTelegramStatus extends RemoteBotStatus {
  paired: boolean;
  chatId: string;
  /** The live single-use pairing code, if one is outstanding. */
  pairCode: string | null;
}

export interface RemoteStatus {
  discord: RemoteDiscordStatus;
  telegram: RemoteTelegramStatus;
  tradingEnabled: boolean;
  alertsEnabled: boolean;
}

/** Everything the renderer may ask the terminal to do. Note what is NOT here:
 *  no URL, no host, no endpoint path. The renderer names an ENTITY (a ticker),
 *  a COLUMN, an INTERVAL — main and the python backend decide which of their
 *  hardcoded hosts to contact. That is the structural fix for SSRF; a URL
 *  validator in the middle would be the fragile one. */
// ── AI market analysis ──────────────────────────────────────────────────

export type AiProvider = 'anthropic' | 'openai';

/** What the model thinks of the price, against its own fair value. Always
 *  'unclear' when `fairValueCents` is null — a verdict with no number behind
 *  it is a naked opinion rendered next to real prices. */
export type AiVerdict = 'cheap' | 'rich' | 'fair' | 'unclear';

export interface AiInsight {
  heading: string;
  body: string;
}

export interface AiCitation {
  title: string;
  url: string;
}

export interface AiAnalysis {
  ticker: string;
  provider: AiProvider;
  model: string;
  webSearchUsed: boolean;

  summary: string;
  drivers: AiInsight[];
  /** What the resolution rules literally require. `null` when the market
   *  record carried no rules text — absent, not "no traps". */
  resolutionNotes: string | null;

  /** The directional read, in cents. `null` when the model declined to commit,
   *  which is a real answer and renders as an em dash. NEVER defaulted to 50:
   *  a made-up fair value is the one number in this payload someone would
   *  actually trade on. */
  fairValueCents: number | null;
  fairValueLowCents: number | null;
  fairValueHighCents: number | null;
  verdict: AiVerdict;
  confidence: 'low' | 'medium' | 'high';
  /** Observables that would move the estimate. The useful half of a forecast. */
  wouldChangeMyMind: string[];

  /** Sources the model actually opened, when web search was on. */
  citations: AiCitation[];
  /** Set ONLY when the reply could not be parsed as the expected object — it
   *  carries what the model actually said, so a formatting miss shows the
   *  analysis instead of throwing it away. `null` on a clean parse. */
  raw: string | null;

  inputTokens: number | null;
  outputTokens: number | null;
  /** `null` for providers whose per-token price we do not have. An estimate
   *  we cannot ground is worse than no estimate. */
  costUsd: number | null;
  elapsedSec: number;
  generatedAt: string;
}

export interface AiStatus {
  provider: AiProvider;
  model: string;
  webSearch: boolean;
  /** Whether the SELECTED provider has a key. */
  hasKey: boolean;
  /** Per provider, so Settings can show both without switching. */
  keys: Record<AiProvider, boolean>;
  models: Record<AiProvider, string[]>;
  providers: AiProvider[];
}

/** Analysis is a normal outcome or a MESSAGE, never a thrown error: "set your
 *  API key in Settings" is a state the panel renders, not a crash. */
export type AiAnalyzeResult =
  | { ok: true; analysis: AiAnalysis }
  | { ok: false; error: string };


export interface TerminalApi {
  discover: (args: {
    column: DiscoverColumn; limit?: number; refresh?: boolean;
    filters?: DiscoverFilters;
  }) => Promise<DiscoverResult>;
  search: (args: { query: string; limit?: number }) => Promise<DiscoverResult>;
  market: (args: { ticker: string }) => Promise<MarketDetail>;
  book: (args: { ticker: string }) => Promise<OrderBookSnapshot>;
  candles: (args: { ticker: string; intervalMin: CandleInterval; lookbackMin?: number }) =>
    Promise<CandleSeries>;
  tape: (args: { ticker: string; limit?: number }) => Promise<TapeResult>;
  portfolio: () => Promise<TerminalPortfolio>;
  orders: () => Promise<{ orders: RestingOrder[]; note: string | null }>;
  history: (args?: { limit?: number }) => Promise<ManualHistory>;
  rules: (args?: { limit?: number }) => Promise<RuleList>;
  armRule: (req: RuleRequest) => Promise<TerminalRule>;
  cancelRule: (args: { id: number }) => Promise<{ ok: boolean; message: string }>;
  micro: (args: { ticker: string; probeCents?: number }) => Promise<Microstructure>;
  hosts: () => Promise<NetworkReport>;
  /** The same question on Polymarket. Read-only — this app never sends an
   *  order to Polymarket. */
  crossVenue: (args: { ticker: string }) => Promise<CrossVenueResult>;
  /** Remote control. Bot tokens are credentials and never travel through
   *  config — they go to the same encrypted store as the API keys. */
  remoteStatus: () => Promise<RemoteStatus>;
  remoteSetToken: (args: { which: 'discord' | 'telegram'; token: string }) =>
    Promise<{ ok: boolean; hasToken: boolean }>;
  remotePairCode: () => Promise<{ code: string; ttlSec: number }>;
  remoteUnpair: (args: { which: 'discord' | 'telegram' }) => Promise<{ ok: boolean }>;
  remoteTest: () => Promise<{ sent: { which: string; ok: boolean; error: string | null }[] }>;
  /** A standing instruction fired. */
  onRule: (cb: (d: { rule: TerminalRule; message: string }) => void) => () => void;
  preview: (req: TicketRequest) => Promise<TicketPreview>;
  submit: (req: TicketRequest) => Promise<TicketResult>;
  cancel: (args: { orderId: string }) => Promise<TicketResult>;
  /** Move collateral between Kalshi exchange shards. REAL money: the caller
   *  must confirm first, but every rail (amount, shard range, and refusing to
   *  overdraw the source) is enforced in the backend regardless. */
  shardTransfer: (args: { amountUsd: number; fromShard: number; toShard: number })
    => Promise<{ ok: boolean; message: string; transferId?: string }>;
  watchlist: () => Promise<string[]>;
  setWatched: (args: { ticker: string; watched: boolean }) => Promise<string[]>;

  /** AI analysis. The renderer names a TICKER and nothing else — it cannot
   *  send prompt text, and it cannot name a provider host. The whole prompt is
   *  built in the backend from a market detail the backend fetched itself. */
  aiStatus: () => Promise<AiStatus>;
  aiSetKey: (args: { provider: AiProvider; key: string })
    => Promise<{ ok: boolean; provider: AiProvider; hasKey: boolean }>;
  aiAnalyze: (args: { ticker: string }) => Promise<AiAnalyzeResult>;
}
