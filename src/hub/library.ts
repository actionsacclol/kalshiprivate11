import type { TurbineStrategy } from '@shared/types';

/** One strategy's LAST SAVED backtest, as the user's own data produced it. */
export interface SavedBacktest {
  name: string;
  /** Net cents per contract after fees. */
  net: number;
  t: number | null;
  n: number | null;
}

// The Spaceship's backtest chamber, between real runs, shows a STATIC
// readout of the last saved results: the only verdicts the hub may read are
// the ones already on disk. It is never a timer source: an earlier build
// re-"ran" these rows every 12-18 s so the chamber always looked busy. A run
// now animates only when one really finishes (state/activity.ts).
//
// `turbine.library()` WITHOUT `rerun` reads two JSON files (the imported
// strategy library and the last saved backtest results) in a worker thread:
// no replay, no network. WITH `rerun` it replays every strategy over the
// tick database, which is minutes of CPU, so the hub never passes it. The
// simulation build's chamber also invented a random verdict whenever this
// came back empty, and its optimizer called `turbine.optimize` (the real Coin
// Optimizer, in a subprocess) every ~20 s; both are gone. One read per ten
// minutes at most, shared by every mount, so flipping between scenes doesn't
// re-read it either.

const TTL_MS = 10 * 60_000;
let cache: { at: number; rows: Promise<SavedBacktest[]> } | null = null;

export function shortStrategy(name: string): string {
  let s = name.replace('★', '').split(/ — | \(/)[0].trim();
  s = s.replace(/^(BTC|ETH|SOL|XRP|DOGE|HYPE|BNB)\s+15m\s+/i, '');
  if (s.length > 20) s = s.split(' ').slice(-2).join(' ');
  return s;
}

/** Strategies that have a saved result; one without is not "0¢ edge". */
export function savedBacktests(strategies: TurbineStrategy[] | null | undefined): SavedBacktest[] {
  const out: SavedBacktest[] = [];
  for (const st of strategies ?? []) {
    const net = st.backtest?.netCentsPerContract;
    if (typeof net !== 'number' || !Number.isFinite(net)) continue;
    out.push({ name: shortStrategy(st.name), net, t: st.backtest?.t ?? null, n: st.backtest?.n ?? null });
  }
  return out;
}

/** A positive mean is not an edge on its own: under t = 2 it is the backtest
 *  that loses money live. Unknown t is not a pass. */
export function hasEdge(b: SavedBacktest): boolean {
  return b.net > 0 && typeof b.t === 'number' && b.t >= 2;
}

export function loadSavedBacktests(now = Date.now()): Promise<SavedBacktest[]> {
  if (cache && now - cache.at < TTL_MS) return cache.rows;
  const rows = (async () => {
    try {
      const lib = await window.krypt?.turbine?.library?.();
      return savedBacktests(lib?.strategies);
    } catch {
      return [];
    }
  })();
  cache = { at: now, rows };
  return rows;
}
