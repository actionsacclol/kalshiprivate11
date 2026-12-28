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

import type { AiAppId, AiAppState, ConfigTarget } from './aiApps';
import type { BookEnv } from './types';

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
  /** When the market is expected to be over: its close, or for a game the
   *  expected end, which is days before the close Kalshi states (it keeps a
   *  game open in case it runs late). `minutesToEnd` is 0 once that end has
   *  passed while the market is still open. Trading runs until the close, so
   *  order checks use `minutesToClose`. Absent on rows from an older engine. */
  endsAt?: string | null;
  minutesToEnd?: number | null;
  endsBeforeClose?: boolean;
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
  /** Whole contracts, rounded DOWN: what a sell can be sized from. */
  contracts: number;
  /** What Kalshi holds when it is not a whole number (10.6, 0.46): the cost
   *  and the value are for all of it. null when `contracts` says it all. */
  contractsExact?: number | null;
  /** Why the part of a contract cannot be sold from the app. */
  partNote?: string | null;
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
  /** Kalshi's exchange-balances page — where a user moves collateral
   *  between shards. Sent by the backend: the renderer names no hosts. */
  shardTransferUrl: string;
  env: BookEnv;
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
  /** The account mode this ticket was filled in under. The backend refuses
   *  the order if the app is in the other mode by the time it arrives. */
  expectMode?: 'paper' | 'live';
}

/** Priced entirely in the python backend — the renderer never computes what an
 *  order costs and then sends the number back. */
export interface TicketPreview extends TicketRequest {
  costUsd: number | null;
  /** The fee if the order trades at once: the dearer case, and the one the
   *  totals use. */
  feeUsd: number | null;
  /** The fee if it waits and is filled later: nothing on most series, a
   *  quarter of `feeUsd` on the big sports and Fed ones. */
  feeRestingUsd?: number | null;
  /** false = this series' own fee was not read; both are Kalshi's general
   *  formula, an estimate. */
  feeKnown?: boolean;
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
  /** Set on a refusal the renderer can act on, e.g. 'mode_mismatch'. */
  code?: string;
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
  env: BookEnv;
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
  env: BookEnv;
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

/** The renderer names one of these and a model id — never a host or URL.
 *  `ollama` and `lmstudio` run on this machine and take no key. */
export type AiProvider =
  | 'anthropic' | 'openai' | 'openrouter' | 'gemini' | 'ollama' | 'lmstudio';

/** What a provider can do, from the backend's capability table. Rendered so
 *  Settings can say "no web search on a local model" instead of offering a
 *  switch that would quietly do nothing. */
export interface AiProviderCaps {
  label: string;
  local: boolean;
  needsKey: boolean;
  webSearch: boolean;
  webSearchHow: string;
  /** 'all' = every model we send can call tools; 'per-model' = Test
   *  connection says, and Autopilot checks before every run. */
  tools: 'all' | 'per-model';
  toolsHow: string;
  tokens: string;
  /** 'published' our price table; 'provider' the provider reports its own
   *  charge; 'none' no grounded price (cost renders as an em dash); 'free'
   *  runs on this machine. */
  pricing: 'published' | 'provider' | 'none' | 'free';
  catalogue: 'curated' | 'listed';
  modelsEndpoint: string;
}

/** "Test connection". Free endpoints only — a model listing, never a billed
 *  completion. `tools` is whether the selected model can drive Autopilot,
 *  when the provider could say. */
export interface AiProviderCheck {
  ok: boolean;
  provider: AiProvider;
  message: string;
  model?: string;
  models?: string[];
  modelInfo?: { id: string; tools: boolean | null; context: number | null; loaded: boolean | null }[];
  tools?: boolean;
  webSearch?: boolean;
}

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
  /** Whether an analysis could be attempted on the SELECTED provider: a key
   *  is stored, or none is needed (local). Whether the local server is up is
   *  `aiCheckProvider`'s question. */
  hasKey: boolean;
  /** Per provider: whether a key is STORED. Always false for local ones. */
  keys: Record<AiProvider, boolean>;
  /** Curated lists for Anthropic/OpenAI; suggestions plus the last free
   *  listing for the rest. */
  models: Record<AiProvider, string[]>;
  providers: AiProvider[];
  capabilities: Record<AiProvider, AiProviderCaps>;
  /** USD per million tokens, ONLY for models with a published price. A model
   *  missing here has no estimate, never a guessed one. */
  prices?: Record<string, { inPerMTok: number; outPerMTok: number }>;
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
  /** Key / connection test on free endpoints (model listings) only. The
   *  renderer names a provider; the backend picks host, key and endpoint. */
  aiCheckProvider: (args: { provider: AiProvider }) => Promise<AiProviderCheck>;
  aiAnalyze: (args: { ticker: string }) => Promise<AiAnalyzeResult>;
  /** Every AI fair value scored against the market once it settles. */
  aiScoreboard: () => Promise<ForecastScoreboard>;

  /** AI agents over MCP (Cursor / Claude / Codex). */
  mcpStatus: () => Promise<McpStatus>;
  /** A new token for ONE named agent (Default when omitted). Clients
   *  configured as that agent stop working; the others are untouched. */
  mcpRotateToken: (args?: { agentId?: string }) => Promise<{ ok: boolean }>;
  /** Puts the client config — that agent's token included — on the
   *  clipboard from the main process. Returns only `{ ok }`: the renderer
   *  never holds a token. `agentId` defaults to the Default agent. */
  mcpCopyConfig: (args: { client: ConfigTarget; agentId?: string }) => Promise<{ ok: boolean }>;
  /** curl + Python `requests` examples for the HTTP API, token included, put
   *  on the clipboard by main. Same rule as mcpCopyConfig: only `{ ok }` here. */
  mcpCopyHttpSnippet: (args?: { agentId?: string }) => Promise<{ ok: boolean }>;
  /** The AI apps on this computer, and whether each one holds a working entry
   *  for this agent. */
  mcpApps: (args: { agentId: string }) => Promise<AiAppState[]>;
  /** Main writes (or takes out) this agent's entry in that app's own config
   *  file: a dated backup first, everything else kept, a file with a mistake
   *  in it refused. `message` says why when it did not work. */
  mcpConnectApp: (args: { client: AiAppId; agentId: string }) => Promise<{ ok: boolean; message: string }>;
  mcpDisconnectApp: (args: { client: AiAppId; agentId: string }) => Promise<{ ok: boolean; message: string }>;
  /** llms.txt, for an AI that cannot connect: on the clipboard, or saved. */
  aiGuide: (to: 'clipboard' | 'file') => Promise<{ ok: boolean; message?: string }>;
  /** Opens the folder that client reads its config from. Takes no path. */
  mcpOpenConfigFolder: (args: { client: AiAppId }) => Promise<{ ok: boolean; message?: string }>;
  /** Close one agent's PAPER positions at the bid. Nothing live is touched. */
  agentsClosePaper?: (args: { agentId: string }) => Promise<{
    ok?: boolean; message?: string;
    closed?: { ticker: string; side: string; contracts: number; avgPriceCents: number | null; feeUsd: number | null }[];
    /** What could not be sold (no bid), and why. */
    open?: { ticker: string; side: string; contracts: number; reason: string }[];
  }>;
  /** Every connection, one row each, with a fix for the broken ones. `deep`
   *  runs the network checks (signed Kalshi read, AI key check, loopback
   *  call); pass it only on the user's click. */
  healthCheck: (args?: { deep?: boolean }) => Promise<HealthReport>;
  mcpActivity: (args?: { limit?: number }) => Promise<McpActivity>;
  mcpPaperReset: () => Promise<{ ok: boolean; removed: Record<string, number> }>;
  /** Approve or reject a live agent order waiting for the user. Approval is
   *  re-vetted against the market as it is now before anything is sent. */
  mcpDecide: (args: { id: number; approve: boolean }) => Promise<{ ok: boolean; message: string }>;
  autopilotStatus: () => Promise<AutopilotStatus>;
  /** Starts one run now (billed to the user's key). Budgets are re-checked. */
  autopilotRunNow: () => Promise<{ ok: boolean; message: string }>;
  /** `approvalId`: only on a real order that waits for the user. */
  onMcpOrder: (cb: (d: { mode: McpTradeMode | 'action'; message: string; approvalId?: number }) => void) => () => void;
  /** Agent clients seen this session (backend memory only — no network). */
  mcpSeen: () => Promise<McpSeen>;
  /** Every agent tool call, from the backend's one dispatcher. Throttled
   *  there; fields are whitelisted there (no args, no token). */
  onMcpToolCall: (cb: (d: McpToolCallEvent) => void) => () => void;
}

/** One agent tool call (or a client connecting), as the backend built it in
 *  mcp_server.call_tool. Every string here passed a shape and secret check;
 *  free text an AI wrote (a search query, a rationale) is never included. */
export interface McpToolCallEvent {
  v: 1;
  kind: 'call' | 'connect';
  /** Epoch ms. */
  at: number;
  /** The handshake's client name + version ("claude-code 2.1"), or
   *  "autopilot (<model>)"; "unknown" when it had nothing safe to show. */
  client: string;
  /** Set by a non-MCP transport (e.g. the HTTP API); null for MCP. */
  transport: string | null;
  /** The model the client last named in record_forecast, if any. */
  model: string | null;
  tool: string | null;
  /** refused = a rail or a bad argument said no; error = it broke. */
  outcome: 'ok' | 'refused' | 'error';
  /** The first line of the refusal, scrubbed. */
  reason: string | null;
  durationMs: number;
  summary: string;
  ticker: string | null;
  fairCents: number | null;
  /** Best side's edge after fees (10-lot), from record_forecast's answer. */
  edgeCents: number | null;
  /** record_forecast: the market mid it was argued against (the backend's
   *  own read, 1..99); null when there was no two-sided quote. */
  midCents?: number | null;
  side: 'yes' | 'no' | null;
  /** Order tools: the trade mode the call ran under. */
  mode: 'paper' | 'live' | null;
  /** place_order: it was queued for the user's OK, not sent. */
  pending?: boolean;
  /** Events the backend's throttle dropped just before this one. */
  suppressed?: number;
  /** The named agent the caller's TOKEN resolved to (never what it claims). */
  agentId?: string | null;
  /** That agent's name — user text, cleaned and capped by the backend. */
  agentName?: string | null;
}

export interface McpSeen {
  clients: { client: string; firstAt: number; lastAt: number; calls: number; model: string | null; agentId?: string }[];
  /** Per named agent, this session: memory only. */
  agents?: { agentId: string; firstAt: number; lastAt: number; calls: number; clients: string[] }[];
  server?: { running: boolean; error: string | null };
  now: number;
}

// ── Forecast scoreboard ─────────────────────────────────────────────────────

/** `too-few` under the minimum sample; `indistinguishable` inside two
 *  standard errors. The scoreboard does not crown a winner it cannot back. */
export type ForecastVerdict = 'too-few' | 'indistinguishable' | 'ai-better' | 'market-better';

export interface ForecastScore {
  /** Settled markets with a forecast. */
  n: number;
  /** Of those, how many had a two-sided market quote to compare against. */
  nPaired: number;
  /** Brier score, lower is better. `null` when there is nothing to score. */
  brierAi: number | null;
  /** The AI's Brier on the paired subset only — the like-for-like number. */
  brierAiPaired: number | null;
  brierMarket: number | null;
  /** 1 − brierAi/brierMarket on the paired subset. >0 = AI's error smaller. */
  skill: number | null;
  diffMean: number | null;
  diffSe: number | null;
  verdict: ForecastVerdict;
  /** Markets behind `nPaired`: the legs of one event count as one event.
   *  Optional, like the next: an older backend does not send it. */
  nPairedMarkets?: number;
  /** Settled forecasts left out of the comparison because the market's bid
   *  and ask were too far apart for their middle to be a price. */
  nWideSpread?: number;
}

export interface ForecastRow {
  id: number;
  createdAt: string | null;
  ticker: string;
  title: string | null;
  source: 'panel' | 'mcp';
  model: string | null;
  /** The MCP client that recorded it; null for the Analyse button (and for
   *  agent forecasts recorded before the client was stored apart). */
  client: string | null;
  /** The named agent that made it; null for the Analyse button. */
  agentId?: string | null;
  fairValueCents: number | null;
  marketMidCents: number | null;
  /** YES payout 0..1; `null` until the market settles. */
  outcome: number | null;
  resolvedAt: string | null;
  brierAi: number | null;
  brierMarket: number | null;
  /** True when the quote was too wide to compare with (`marketMidCents` is
   *  then null). Optional: an older backend does not send it. */
  wideSpread?: boolean;
  /** Where the quote it is scored against came from: the order book ('book',
   *  'feed') or Kalshi's cached market page ('page'). Null: nobody said. */
  quoteSource?: string | null;
}

export interface ForecastScoreboard {
  totalForecasts: number;
  pending: number;
  resolved: number;
  scoredMarkets: number;
  minScored: number;
  /** Settled events needed before "ahead of the market" can be said (100),
   *  and the widest bid-ask, in cents, whose middle counts as a price (10).
   *  Optional: an older backend does not send them. */
  minScoredAhead?: number;
  maxSpreadCents?: number;
  overall: ForecastScore;
  bySource: (ForecastScore & { source: 'panel' | 'mcp' })[];
  buckets: { lo: number; hi: number; n: number; meanForecast: number; hitRate: number }[];
  /** One row per distinct (source, client, model, named agent), scored on
   *  its own calls.
   *  Optional: an older backend does not send it. */
  byForecaster?: ForecasterScore[];
  /** One row per named agent (agent forecasts only), scored on its own
   *  calls. Optional: an older backend does not send it. */
  byAgent?: AgentScore[];
  recent: ForecastRow[];
}

export interface AgentScore extends ForecastScore {
  agentId: string;
  total: number;
  pending: number;
  lastAt: string | null;
}

export interface ForecasterScore extends ForecastScore {
  source: 'panel' | 'mcp';
  client: string | null;
  model: string | null;
  /** The named agent behind these calls ("default" for the Default agent and
   *  legacy agent rows); null for the Analyse button. Optional: an older
   *  backend grouped by client and model only. */
  agentId?: string | null;
  total: number;
  pending: number;
  lastAt: string | null;
  /** Its latest unsettled call per market from the last 48 h, newest first. */
  open: { ticker: string; fairValueCents: number; marketMidCents: number | null; createdAt: string | null }[];
}

// ── AI agents (MCP) ─────────────────────────────────────────────────────────

export type McpTradeMode = 'off' | 'paper' | 'live';
export interface McpRails {
  maxOrderUsd: number;
  dailySpendUsd: number;
  maxOpenPositions: number;
  minEdgeCents: number;
  dailyLossUsd: number;
  forecastTtlMin: number;
}

export interface McpStatus {
  enabled: boolean;
  running: boolean;
  port: number;
  lastError: string | null;
  hasToken: boolean;
  tradeMode: McpTradeMode;
  env: string;
  calls: number;
  lastCallAt: string | null;
  lastTool: string | null;
  /** Client names from the MCP handshake, e.g. "claude-code 2.1", and HTTP
   *  callers as "http:<user-agent>". Self-declared labels, not identities. */
  clients: string[];
  /** The most recent client to make a request this session. */
  lastSeen: { client: string; at: string } | null;
  /** The plain HTTP API (/api/v1) is switched on. */
  httpEnabled: boolean;
  spentTodayUsd: number;
  rails: McpRails;
  permissions: Record<McpPermission, boolean>;
  liveApproval: boolean;
  /** Live agent orders waiting for the user. */
  pending: McpOrderRow[];
  /** Today's agent P&L for the loss stop; `null` when trading is off. */
  lossToday: {
    realizedUsd: number; unrealizedUsd: number; lossUsd: number; unmarked: string[];
    /** Cost of positions with no bid to mark at, counted at cost in the stop. */
    unmarkedCostUsd?: number;
    /** Live: positions could not be read, so buys are refused until they can. */
    positionsUnreadable?: boolean;
  } | null;
  /** Tools a client sees right now. Clients cache the list: after changing a
   *  permission, reconnect the client to see the new set. */
  toolCount: number;
  /** Per named agent: token present (never the token), the mode it actually
   *  trades in, spend today, last seen this session. */
  agents?: McpAgentStatus[];
}

export interface McpAgentStatus {
  id: string;
  hasToken: boolean;
  effectiveMode: McpTradeMode;
  /** The server name its copied configs file it under. */
  serverName: string;
  spentTodayUsd: number | null;
  /** Epoch ms, this session; null if not seen since the app started. */
  lastSeenAt: number | null;
  calls: number;
  clients: string[];
}

// ── Connection health ───────────────────────────────────────────────────────

export type HealthStatus = 'ok' | 'warn' | 'fail' | 'off';

/** What a row's button does. `nav` names an in-app page; `copy` carries a
 *  command the backend built from its own values — never a secret. */
export type HealthAction =
  | { kind: 'nav'; page: string; label: string }
  | { kind: 'copy'; text: string; label: string };

export interface HealthRow {
  id: string;
  label: string;
  status: HealthStatus;
  detail: string;
  fix: string | null;
  action: HealthAction | null;
  /** This check CAN touch the network, so it only does on "Run checks". */
  network: boolean;
  /** This result came from an end-to-end probe, not local state. */
  tested: boolean;
}

export interface HealthReport {
  checkedAt: string;
  deep: boolean;
  rows: HealthRow[];
}

export type McpPermission =
  | 'mcp_allow_research' | 'mcp_allow_scripts' | 'mcp_allow_script_run'
  | 'mcp_allow_config' | 'mcp_allow_live_switches';

/** A non-order agent action: a script saved or switched, a setting changed —
 *  or the refusal of one. */
export interface McpActionRow {
  id: number;
  at: string;
  client: string | null;
  tool: string;
  ok: boolean;
  summary: string;
}

export interface McpOrderRow {
  id: number;
  at: string;
  env: string;
  mode: 'paper' | 'live';
  client: string | null;
  /** The named agent that asked; legacy rows belong to Default. */
  agentId?: string;
  /** null when that agent has since been deleted. */
  agentName?: string | null;
  ticker: string;
  side: 'yes' | 'no';
  action: 'buy' | 'sell';
  count: number;
  priceCents: number;
  forecastId: number | null;
  committedUsd: number | null;
  ok: boolean;
  orderId: string | null;
  filled: number | null;
  avgFillCents: number | null;
  message: string;
  /** `unknown`: the send errored after it may have reached Kalshi — it keeps
   *  counting against the caps until someone looks. `cancelled`: the agent
   *  cancelled it; `filled` is what it actually traded. */
  status: 'pending' | 'deciding' | 'approved' | 'rejected' | 'expired' | 'failed'
    | 'unknown' | 'cancelled' | null;
}

export interface PaperPosition {
  ticker: string;
  title: string | null;
  side: 'yes' | 'no';
  contracts: number;
  avgCostCents: number;
  costUsd: number;
  /** Best bid on the held side. `null` = nobody bidding, so no mark. */
  markCents: number | null;
  unrealizedUsd: number | null;
  /** Whose position: positions are kept per named agent. */
  agentId?: string;
}

/** One named agent's paper record. */
export interface AgentPaperSummary {
  agentId: string;
  realizedUsd: number;
  /** null when a held side has no bid to mark at — unmarked is not $0. */
  unrealizedUsd: number | null;
  openPositions: number;
  fills: number;
}

export interface PaperBook {
  bankrollUsd: number;
  cashUsd: number;
  realizedUsd: number;
  positions: PaperPosition[];
  fills: {
    id: number; at: string; ticker: string; side: 'yes' | 'no';
    kind: 'buy' | 'sell' | 'settle'; contracts: number; priceCents: number;
    feeUsd: number; cashDeltaUsd: number; forecastId: number | null;
  }[];
}

export interface AutopilotRun {
  id: number;
  startedAt: string;
  finishedAt: string | null;
  trigger: 'schedule' | 'manual';
  provider: string;
  model: string;
  /** 'context': the conversation outgrew the model's window and the run
   *  stopped rather than let a local server silently truncate it. */
  status: 'running' | 'ok' | 'steps' | 'budget' | 'context' | 'stopped' | 'error';
  steps: number;
  inputTokens: number | null;
  outputTokens: number | null;
  /** True when some turn reported no usage and its tokens were estimated
   *  from text length (local servers). Absent on older backends. */
  tokensEstimated?: boolean;
  /** `null` where the provider publishes no per-token price. */
  costUsd: number | null;
  summary: string;
  error: string | null;
  tools: { tool: string; ok: boolean; brief: string }[];
}

export interface AutopilotStatus {
  enabled: boolean;
  running: boolean;
  startedAt: string | null;
  step: number;
  lastError: string | null;
  nextRunAt: string | null;
  /** Why the next run would not start, e.g. no key or budget spent. */
  blockedReason: string | null;
  today: { runs: number; tokens: number; costUsd: number | null };
  limits: { intervalMin: number; maxRunsPerDay: number; dailyTokenBudget: number; maxSteps: number };
  provider: string;
  providerLabel?: string;
  model: string;
  /** Where the token budget's numbers come from on this provider. */
  tokenAccounting?: string;
  toolCount: number;
  runs: AutopilotRun[];
  /** The named agent it runs as; name null if that agent no longer exists. */
  agentId?: string;
  agentName?: string | null;
}

export interface McpActivity {
  orders: McpOrderRow[];
  paper: PaperBook;
  /** Per named agent, marked with the same marks as `paper`. */
  paperByAgent?: Record<string, AgentPaperSummary>;
  actions: McpActionRow[];
}
