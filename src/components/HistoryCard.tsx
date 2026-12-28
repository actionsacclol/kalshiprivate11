import { useEffect, useRef, useState } from 'react';
import { Download, Square } from 'lucide-react';
import type { PriceHistory, TraderConfig } from '@shared/types';
import { userMessage } from '../utils/errors';
import { Card } from './common';

/** Minutes a download still needs at the pace seen so far; null until 20 s of
 *  progress have been watched, because the first seconds say nothing. */
export function minutesLeft(
  first: { done: number; at: number } | null, h: { done: number; total: number } | null, now: number,
): number | null {
  if (!first || !h || !h.total) return null;
  const sec = (now - first.at) / 1000;
  const got = h.done - first.done;
  if (sec < 20 || got <= 0) return null;
  return Math.max(1, Math.round(((h.total - h.done) / (got / sec)) / 60));
}

/** Kalshi's older markets come one request each (market_history.MAX_DAYS). */
const MAX_DAYS = 45;

const day = (iso: string) => new Date(iso).toLocaleDateString([], { day: 'numeric', month: 'short' });

/** Downloads Kalshi's public prices, so a backtest does not need weeks of recording. */
export function HistoryCard({ kind, days, config, onDone }: {
  kind: 'markets' | 'moments';
  days: number;
  config: () => Partial<TraderConfig>;
  onDone: () => void;
}) {
  const [h, setH] = useState<PriceHistory | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const was = useRef(false);

  const ask = async (what: () => Promise<PriceHistory | null>) => {
    setBusy(true);
    setErr(null);
    try {
      const r = await what();
      if (r) setH(r);
      else setErr('The engine is not running.');
    } catch (e) {
      setErr(userMessage(e));
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    void window.krypt.crypto15m.priceHistory().then(setH, () => undefined);
  }, []);

  const running = h?.running ?? false;
  useEffect(() => {
    if (!running) {
      if (was.current && h?.kind === kind && h.done > 0) onDone();
      was.current = false;
      return;
    }
    was.current = true;
    const t = setInterval(() => {
      void window.krypt.crypto15m.priceHistory().then((r) => r && setH(r), () => undefined);
    }, 2000);
    return () => clearInterval(t);
    // Only the change from running to stopped matters.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running]);

  // "329 of 19,929" with no time left read as a download that would never end.
  const first = useRef<{ done: number; at: number } | null>(null);
  if (!running) first.current = null;
  else if (h && !first.current) first.current = { done: h.done, at: Date.now() };
  const left = minutesLeft(first.current, h, Date.now());

  const markets = kind === 'markets';
  const have = h && (markets ? h.markets : h.moments);
  return (
    <Card className="mt-4" header={<div className="text-xs text-krypt-muted">Price history</div>}>
      <div className="flex flex-wrap items-center gap-x-6 gap-y-3">
        <div className="max-w-xl flex-1 text-xs leading-relaxed text-krypt-dim">
          {markets ? (
            <p>
              Downloads finished 15m markets from Kalshi, so you can test without recording for weeks.
              One price a minute, so it is less exact than your own recordings.
            </p>
          ) : (
            <p>
              Downloads Kalshi&apos;s real prices around the signals these settings would trade. Without
              them a backtest has to guess what older orders paid.
            </p>
          )}
          {have ? (
            <p className="mt-1">
              {markets ? `${have.toLocaleString()} markets downloaded` : `${have.toLocaleString()} signals priced`}
              {markets && h.from && h.to ? `, ${day(h.from)} to ${day(h.to)}` : ''}
            </p>
          ) : null}
          {markets && days > MAX_DAYS && <p className="mt-1">Downloads reach back {MAX_DAYS} days at most.</p>}
        </div>
        {running ? (
          <button
            onClick={() => void ask(() => window.krypt.crypto15m.stopHistory())}
            disabled={busy}
            className="inline-flex items-center gap-2 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-white disabled:opacity-50"
          >
            <Square className="h-3.5 w-3.5" />
            Stop
          </button>
        ) : (
          <button
            onClick={() => void ask(() => window.krypt.crypto15m.downloadHistory({
              kind, sinceDays: markets ? Math.min(days, MAX_DAYS) : days, config: config(),
            }))}
            disabled={busy}
            className="inline-flex items-center gap-2 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-white transition-colors hover:border-krypt-accent/50 disabled:opacity-50"
          >
            <Download className="h-3.5 w-3.5" />
            {markets ? `Download ${Math.min(days, MAX_DAYS)} days` : 'Download real prices'}
          </button>
        )}
      </div>
      {running && h && (
        <div className="mt-3">
          <div
            role="progressbar" aria-valuemin={0} aria-valuemax={h.total} aria-valuenow={h.done}
            className="h-1.5 overflow-hidden rounded bg-krypt-surface2"
          >
            <div className="h-full bg-krypt-accent" style={{ width: `${h.total ? (h.done / h.total) * 100 : 0}%` }} />
          </div>
          <p className="mt-1 text-xs text-krypt-dim">
            {h.total ? `${h.done.toLocaleString()} of ${h.total.toLocaleString()}` : 'Looking up what is missing…'}.
            {left !== null && ` About ${left} min left.`}
            {' '}It is slow on purpose, so your bot always goes first. You can keep using the app.
          </p>
        </div>
      )}
      {!running && h?.message && h.kind === kind && <p className="mt-2 text-xs text-krypt-dim">{h.message}</p>}
      {err && <p role="alert" className="mt-2 text-xs text-krypt-loss">{err}</p>}
    </Card>
  );
}
