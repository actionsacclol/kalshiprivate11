import type { BacktestVerdictData, Crypto15mBacktest } from '@shared/types';

/** The engine's judgement of a result (python/replay.py `verdict`). Nothing in
 *  this file decides anything: it picks the words for an id. */
export type Verdict = BacktestVerdictData;

const cents = (v: number) => `${v > 0 ? '+' : ''}${v.toFixed(1)}¢`;

/** Green or red only when the verdict says so: a green total that could be luck
 *  reads as proof. Used for the edge and for the totals alike. */
export function edgeTone(r: Crypto15mBacktest): 'good' | 'bad' | undefined {
  const tone = r.verdict?.tone;
  return tone === 'good' || tone === 'bad' ? tone : undefined;
}

const TITLES: Record<Exclude<Verdict['id'], 'no-trades'>, string> = {
  'cannot-judge': 'Cannot be judged',
  'too-few': 'Not enough data to judge',
  'depends-on-fills': 'Depends on your fills',
  'within-data-error': 'Too close to call on this data',
  profitable: 'Profitable in this data',
  losing: 'Losing in this data',
  'could-be-luck': 'Could be luck',
};

/** The title of a verdict by its id alone, for a list of past tests (the Brain's
 *  log keeps the id, not the result). An id this build does not know is shown
 *  as it is, never as a verdict it is not. */
export function verdictTitle(id: string): string {
  if (id === 'no-trades') return 'No orders';
  return (TITLES as Record<string, string>)[id] ?? id;
}

/** replay.LOST_BUT_CLOSE_TITLE: the one verdict whose title depends on its side. */
export const LOST_BUT_CLOSE = 'Lost money in this test, but too close to call';

function tested(v: Verdict): string {
  const d = v.data;
  if (d.kind === 'signals') return 'Tested on signals the app saved.';
  if (d.kind === 'history') {
    const m = d.measured;
    // The engine's own measurement, never a rounder number than it has.
    return m
      ? `Tested on downloaded history: one price a minute. Checked against real trades on ${m.markets} markets, results were between ${Math.abs(m.lowCents).toFixed(1)}¢ per contract below and ${m.highCents.toFixed(1)}¢ above what those trades give.`
      : 'Tested on downloaded history: one price a minute.';
  }
  if (d.kind === 'history-trades') {
    // Its own measurement: the same markets were far nearer the full record
    // with their trades, so the figures for one price a minute are not this test's.
    const m = d.measured;
    return m
      ? `Tested on downloaded history with Kalshi’s list of every trade: fills and stops are placed on those trades. Checked against the full list of trades on ${m.markets} markets, results were between ${Math.abs(m.lowCents).toFixed(1)}¢ per contract below and ${m.highCents.toFixed(1)}¢ above what that list gives.`
      : 'Tested on downloaded history with Kalshi’s list of every trade.';
  }
  if (d.kind === 'history-mixed') {
    // By markets, as the verdict counts them: a market with one price a
    // minute that got no order is still one the test may have misjudged.
    const m = d.historyMarkets;
    // Markets whose list of trades starts part-way in (the download stops at a
    // page cap). Counted apart by the engine: as "with every trade" a run of 48
    // such markets read "48 of 48" while 45 of 46 orders ran on minute prices.
    const part = (m as { partTrades?: number } | null | undefined)?.partTrades ?? 0;
    if (m && part > 0) {
      const all = m.withTrades + part + m.minutesOnly;
      return m.minutesOnly > 0
        ? `Tested on downloaded history: ${m.withTrades} of ${all} markets with Kalshi’s list of every trade, ${part} with their trades only from part-way in, the others on one price a minute.`
        : `Tested on downloaded history: ${m.withTrades} of ${all} markets with Kalshi’s list of every trade, the others with their trades only from part-way in.`;
    }
    return m
      ? `Tested on downloaded history: ${m.withTrades} of ${m.withTrades + m.minutesOnly} markets with Kalshi’s list of every trade, the others on one price a minute.`
      : 'Tested on downloaded history: some markets with Kalshi’s list of every trade, the others on one price a minute.';
  }
  if (d.kind === 'late-snapshots') {
    return 'Tested on old recordings whose prices were about 25 seconds late: results on them are too good.';
  }
  if (d.kind === 'mixed' && d.orders > 0) {
    return `${d.lateOrders} of ${d.orders} orders were tested on old recordings whose prices were about 25 seconds late, which flatters a result.`;
  }
  return 'Tested on the app’s own recordings.';
}

/** What the edge number is worth. A backtest that prints "+1.4¢" on its own
 * reads as proof, even when the same trades fit a loss just as well. */
export function BacktestVerdict({ res }: { res: Crypto15mBacktest }) {
  const v = res.verdict;
  // "No trades" is said by the page itself.
  if (!v || v.id === 'no-trades') return null;
  const { fills } = res;
  const { lowCents: lo, highCents: hi, allFilledCents: all } = v;
  const tone = v.tone === 'good' ? 'text-krypt-win' : v.tone === 'bad' ? 'text-krypt-loss' : 'text-krypt-warn';
  return (
    <div className="mt-3 text-xs leading-relaxed text-krypt-muted">
      <div className={`text-sm font-semibold ${tone}`}>
        {/* The engine's own title for a loss inside the data's error; the screen decides nothing. */}
        {v.title === LOST_BUT_CLOSE ? 'Lost money in this test, but too close to call' : TITLES[v.id]}
      </div>
      <p>
        {v.id === 'cannot-judge' ? v.reason
          : v.id === 'too-few' || lo == null || hi == null
            ? 'A range needs at least 30 separate events, with 10 winning and 10 losing ones.'
            : `The likely edge is between ${cents(lo)} and ${cents(hi)} per contract, after fees${all != null ? ', counting only the fills we can see' : ''}.`}
        {v.id === 'within-data-error' && v.dataErrorCents != null && (v.dataErrorBothWays
          ? ` Results on downloaded prices were up to about ${v.dataErrorCents.toFixed(1)}¢ per contract off when checked against real trades, so this data cannot tell a profit from a loss.`
          : ` Prices recorded late can flatter this result by up to about ${v.dataErrorCents.toFixed(1)}¢ per contract, so this data cannot tell a profit from a loss.`)}
      </p>
      {res.n > 0 && (v.tries ?? 0) > 1 && (
        // The best of many versions looks better than it is. The engine widened
        // the range for the count (python/replay.py tries_low_cents).
        <p>
          {v.triesLowCents != null && v.triesHeld != null
            ? (!v.triesHeld
              ? `${v.tries} versions of a script have been tested on this data, and the best of many tries looks better than it is. Allowing for that many tries the range starts at ${cents(v.triesLowCents)}, which is not enough to call it a profit.`
              : `${v.tries} versions of a script have been tested on this data. Allowing for that many tries the range still starts above zero, at ${cents(v.triesLowCents)}.`)
            : `${v.tries} versions of a script have been tested on this data. Each new version makes a good result more likely to be luck.`}
        </p>
      )}
      {res.n > 0 && (
        <p>
          {v.events} separate events: {v.eventsWon} made money, {v.eventsLost} did not. {tested(v)}
        </p>
      )}
      {res.n > 0 && !!v.sizeAssumedOrders && v.id !== 'cannot-judge' && (
        <p>
          {v.sizeAssumedOrders} of {v.filledOrders ?? res.n} filled orders were for more than one contract, with no
          record of how much was on offer, so each was assumed to fill in full at one price. In a thin market part
          of such an order costs more or does not fill.
          {v.sizeAssumed && ' So a profit shown here is not proven for that order size.'}
        </p>
      )}
      {res.n > 0 && !!v.data.bareOrders && (
        <p>
          {v.data.bareOrders} of {v.data.orders} orders are in markets with only saved snapshots, where it is not
          recorded whether the prices were current.
        </p>
      )}
      {fills && fills.orders > 0 && (
        <p>
          {fills.orders} orders placed, {fills.orders - fills.unfilled} filled
          {fills.stopLoss > 0 && `, ${fills.stopLoss} stopped out`}
          {fills.takeProfit > 0 && `, ${fills.takeProfit} took profit`}
          {!!fills.exitMissed && `, ${fills.exitMissed} could not be sold in time`}.
          {all != null && ` If every order had filled, the edge would be ${cents(all)}. Real results should land between the two.`}
        </p>
      )}
    </div>
  );
}
