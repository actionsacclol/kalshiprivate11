import { useState } from 'react';
import { Scale } from 'lucide-react';
import type { RealityCheck, RealityResult, RealitySummary } from '@shared/types';
import { userMessage } from '../utils/errors';
import { fmtUsd } from '../utils/format';
import { Card } from './common';

/** What the comparison shows (python/reality_check.py `_verdict`). The engine
 *  decides it: "match" needs the same orders to fill, the same endings and a
 *  small gap order by order. An average near zero alone read as a match while
 *  30 of 40 orders had filled differently. */
type Match = NonNullable<RealitySummary['verdict']>;
type Summary = RealitySummary;

const TITLES: Record<Match['id'], string> = {
  'too-few': 'Too few orders to judge',
  'nothing-filled': 'No filled orders to compare',
  better: 'Backtests look better than your results',
  worse: 'Backtests look worse than your results',
  'fills-differ': 'Backtests fill different orders than you got',
  'exits-differ': 'Backtests end trades differently than yours did',
  'orders-differ': 'Backtests are off order by order',
  match: 'Backtests match your results',
};

const signed = (v: number) => `${v > 0 ? '+' : ''}${v.toFixed(1)}¢`;

const EXITS: Record<string, string> = {
  stop_loss: 'stopped out', take_profit: 'took profit', settlement: 'held to the end',
};

function told(r: RealityResult) {
  if (r.cents == null) return 'not filled';
  return `${r.contracts} at ${r.cents}¢, ${EXITS[r.exit] ?? r.exit}`;
}

function Verdict({ s }: { s: Summary }) {
  const v = s.verdict;
  if (!v) return null;
  const gap = s.gapPerTradedCents;
  const typical = s.typicalGapCents;
  const tone = v.tone === 'good' ? 'text-krypt-win' : v.tone === 'bad' ? 'text-krypt-loss' : 'text-krypt-warn';
  return (
    <>
      <div className={`text-sm font-semibold ${tone}`}>{TITLES[v.id]}</div>
      {gap == null ? (
        <p className="text-krypt-muted">None of the checked orders filled, for you or in the backtest.</p>
      ) : (
        <p className="text-krypt-muted">
          You got {fmtUsd(s.realPnlUsd, { sign: true })}. The backtest says {fmtUsd(s.testPnlUsd, { sign: true })} for
          the same orders: {signed(gap)} per contract traded{' '}
          {gap > 0 ? 'more than you got' : gap < 0 ? 'less than you got' : 'of difference'}.
          {v.id === 'too-few' && (s.filled != null && s.filled < v.needOrders && s.checked >= v.needOrders
            ? ` ${s.checked} orders were checked, but only ${s.filled} of them filled, for you or in the backtest. ${v.needOrders} or more filled orders give a fair comparison.`
            : ` ${v.needOrders} orders or more give a fair average.`)}
          {v.id === 'fills-differ' && ' The totals are close, but the backtest and you disagree on which orders filled.'}
          {v.id === 'exits-differ' && ' The totals are close, but the trades ended differently.'}
          {v.id === 'orders-differ' && typical != null
            && ` The totals are close only because the errors cancel: a typical order is ${typical.toFixed(1)}¢ per contract off.`}
          {v.id === 'match' && typical != null && ` A typical order is within ${typical.toFixed(1)}¢ per contract.`}
        </p>
      )}
    </>
  );
}

function Side({ title, s }: { title: string; s: Summary }) {
  if (!s.orders) return null;
  return (
    <section className="mt-3 text-xs leading-relaxed">
      <h3 className="mb-1 text-krypt-dim">{title}</h3>
      {s.checked === 0 ? (
        <p className="text-krypt-muted">
          None of these {s.orders} orders can be checked: no prices were recorded around them. Script and
          pair orders are left out.
        </p>
      ) : (
        <>
          <Verdict s={s} />
          <p className="text-krypt-dim">
            {s.checked} of {s.orders} orders checked, {s.detailed} with detailed prices. Filled or not:{' '}
            {s.sameFill} of {s.checked} right.
            {s.onlyTest > 0 && ` ${s.onlyTest} filled only in the backtest.`}
            {s.onlyReal > 0 && ` ${s.onlyReal} filled only for you.`}
            {s.bothFilled > 0 && ` Ending: ${s.sameExit} of ${s.bothFilled} right.`}
            {s.entryGapCents != null && ` Your entry price was ${signed(s.entryGapCents)} against the backtest's.`}
          </p>
          <div className="mt-2 max-h-64 overflow-auto">
            <table className="w-full">
              <thead>
                <tr className="text-left text-krypt-dim">
                  <th className="py-0.5 pr-3 font-normal">Order</th>
                  <th className="py-0.5 pr-3 font-normal">What happened</th>
                  <th className="py-0.5 pr-3 font-normal">Backtest</th>
                  <th className="py-0.5 pr-3 text-right font-normal">You</th>
                  <th className="py-0.5 text-right font-normal">Backtest</th>
                </tr>
              </thead>
              <tbody>
                {s.rows.map((r) => (
                  <tr key={r.id} className="border-t border-krypt-border">
                    <td className="py-1 pr-3 text-white">
                      {r.asset} {r.side} <span className="text-krypt-dim">{r.at.slice(5, 16)}</span>
                    </td>
                    <td className="py-1 pr-3 text-krypt-muted">{told(r.real)}</td>
                    <td className={`py-1 pr-3 ${told(r.real) === told(r.test) ? 'text-krypt-muted' : 'text-krypt-warn'}`}>
                      {told(r.test)}
                    </td>
                    <td className="py-1 pr-3 text-right font-mono text-white">{fmtUsd(r.real.pnlUsd, { sign: true })}</td>
                    <td className="py-1 text-right font-mono text-white">{fmtUsd(r.test.pnlUsd, { sign: true })}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}

/** Replays the bot's own past orders and shows where the backtest was wrong. */
export function RealityCheckCard({ days }: { days: number }) {
  const [res, setRes] = useState<RealityCheck | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const run = async () => {
    setBusy(true);
    setErr(null);
    try {
      const r = await window.krypt.crypto15m.realityCheck({ sinceDays: days });
      setRes(r);
      if (!r) setErr('The engine is not running.');
    } catch (e) {
      setErr(userMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card className="mt-4" header={<div className="text-xs text-krypt-muted">Reality check</div>}>
      <div className="flex flex-wrap items-center gap-x-6 gap-y-3">
        <p className="max-w-xl flex-1 text-xs leading-relaxed text-krypt-dim">
          Replays every 15m order your bot sent in the last {days} days and compares it with what really
          happened. This shows how far you can trust the backtest above.
        </p>
        <button
          onClick={() => void run()}
          disabled={busy}
          className="inline-flex items-center gap-2 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-white transition-colors hover:border-krypt-accent/50 disabled:opacity-50"
        >
          <Scale className="h-3.5 w-3.5" />
          {busy ? 'Checking…' : 'Check my orders'}
        </button>
      </div>
      {err && <p role="alert" className="mt-2 text-xs text-krypt-loss">{err}</p>}
      {res && !res.live.orders && !res.paper.orders && (
        <p className="mt-2 text-xs text-krypt-dim">No finished 15m orders in the last {res.sinceDays} days yet.</p>
      )}
      {res && <Side title="Live orders" s={res.live} />}
      {res && <Side title="Paper orders (their fills are simulated too)" s={res.paper} />}
    </Card>
  );
}
