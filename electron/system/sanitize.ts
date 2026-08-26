/**
 * Input sanitising for the terminal IPC channels.
 *
 * Extracted from ipc.ts so it can be tested: ipc.ts imports `electron`, which
 * cannot load outside a real Electron process, so everything defined in it was
 * unreachable by any test. These are the functions standing between a hostile
 * renderer and a backend that spends money, which makes them the last thing in
 * the codebase that should have been untestable.
 *
 * They are deliberately dumb: no URLs, no paths, no free-form strings that a
 * downstream layer has to interpret. The renderer names an entity, a column,
 * an interval; everything else is clamped or dropped.
 */

/** Kalshi tickers are `[A-Z0-9._-]`. Anything else is not a ticker, and
 *  rejecting it here means no downstream path has to wonder. */
export const TICKER_RE = /^[A-Za-z0-9._-]{1,120}$/;

export function cleanTicker(v: unknown): string {
  const t = String(v ?? '').trim().toUpperCase();
  return TICKER_RE.test(t) ? t : '';
}

export function clampInt(v: unknown, lo: number, hi: number, dflt: number): number {
  // `Number(null)` and `Number('')` are 0, which is finite — so an explicitly
  // null or empty field used to clamp to the MINIMUM rather than fall back to
  // the default. `{ limit: null }` from the renderer meant limit=1, not 60.
  // Absent is absent, whichever way the renderer spells it.
  if (v === null || v === undefined || v === '') return dflt;
  const n = typeof v === 'number' ? v : Number(v);
  if (!Number.isFinite(n)) return dflt;
  return Math.min(hi, Math.max(lo, Math.round(n)));
}

export const DISCOVER_COLUMNS = new Set([
  'trending', 'closing', 'new', 'volume', 'watchlist',
]);

export const CANDLE_INTERVALS = new Set([1, 60, 1440]);

/** Filters carry only numbers and category names — never a URL, never a
 *  free-form query the backend would have to interpret. */
export function cleanFilters(f: unknown): Record<string, unknown> | null {
  if (!f || typeof f !== 'object') return null;
  const src = f as Record<string, unknown>;
  const out: Record<string, unknown> = {};
  const cats = Array.isArray(src.categories)
    ? src.categories.filter((c): c is string => typeof c === 'string').slice(0, 40)
    : [];
  if (cats.length) out.categories = cats;
  for (const [key, lo, hi] of [
    ['minPriceCents', 1, 99], ['maxPriceCents', 1, 99],
    ['minVolume', 0, 1e9], ['maxHoursToClose', 0, 24 * 365],
  ] as const) {
    const v = src[key];
    if (v === undefined || v === null || v === '') continue;
    const n = Number(v);
    if (Number.isFinite(n)) out[key] = Math.min(hi, Math.max(lo, n));
  }
  return Object.keys(out).length ? out : null;
}

/** Normalise a trade ticket. Every rail — credentials, size caps, notional
 *  caps, market status, sell-without-a-position — is enforced AGAIN in the
 *  python backend. This shapes the message; that one is the gate. */
export function cleanTicket(req: unknown): {
  ticker: string;
  side: 'yes' | 'no';
  action: 'buy' | 'sell';
  count: number;
  priceCents: number;
} {
  const r = (req ?? {}) as Record<string, unknown>;
  return {
    ticker: cleanTicker(r.ticker),
    side: r.side === 'no' ? 'no' : 'yes',
    action: r.action === 'sell' ? 'sell' : 'buy',
    count: clampInt(r.count, 0, 1_000_000, 0),
    priceCents: Number(r.priceCents),
  };
}

/** The watchlist is main's state; this only normalises one entry. */
export function nextWatchlist(
  current: string[], ticker: string, watched: boolean, cap = 500,
): string[] {
  const t = cleanTicker(ticker);
  if (!t) return current;
  if (watched) {
    return current.includes(t) ? current : [t, ...current].slice(0, cap);
  }
  return current.filter((x) => x !== t);
}
