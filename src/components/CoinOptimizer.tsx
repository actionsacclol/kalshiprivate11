import { useState } from 'react';
import { Gem, Play, X, AlertTriangle, CalendarClock, Check } from 'lucide-react';
import { cls } from '../utils/format';
import { LOST_BUT_CLOSE } from './BacktestVerdict';
import { optimizerEvent, publishActivity } from '../state/activity';
import type { CoinOptimizeResult, CoinOptimizeAgg, Crypto15mRunner, Crypto15mScheduleSlot } from '@shared/types';
import { userMessage } from '../utils/errors';

const COINS = ['BTC', 'ETH', 'SOL', 'XRP', 'DOGE', 'HYPE', 'BNB'];
const BUCKETS = [1, 2, 3, 4, 6, 8, 12, 24];
const WINDOWS = [7, 14, 30, 60];

const cents = (v: number) => `${v > 0 ? '+' : ''}${v.toFixed(1)}¢`;

function result(a: CoinOptimizeAgg | null | undefined): string {
  if (!a || !a.n || a.netCents == null) return 'no trades';
  const wins = a.winRate != null ? `, ${Math.round(a.winRate * 100)}% won` : '';
  return `${cents(a.netCents)} per contract, ${a.n} trades${wins}`;
}

/** What the held-out result is worth. Never judged on the picking data. The
 *  engine decides (the same verdict a backtest gets); this picks the words. */
export function verdict(a: CoinOptimizeAgg, dataKind?: CoinOptimizeResult['dataKind']): [string, string] {
  if (!a.n) return ['Not checked on newer data', 'text-krypt-warn'];
  const id = a.verdict?.id;
  if (id === 'profitable') return ['Also made money on newer data', 'text-krypt-win'];
  if (id === 'losing') return ['Lost money on newer data', 'text-krypt-loss'];
  if (id === 'within-data-error') {
    return [a.verdict?.title === LOST_BUT_CLOSE ? 'Lost money in this test, but too close to call' : 'Too close to call on this data', 'text-krypt-warn'];
  }
  if (id === 'depends-on-fills') return ['Depends on your fills', 'text-krypt-warn'];
  if (id === 'could-be-luck') return ['Could be luck', 'text-krypt-warn'];
  if (id) return ['Not enough data to judge', 'text-krypt-warn'];
  // An engine that sent no verdict: the range alone, and never a profit on late prices.
  if (a.evLowCents == null || a.evHighCents == null) return ['Not enough data to judge', 'text-krypt-warn'];
  if (a.evLowCents > 0) {
    return dataKind === 'late-snapshots' || dataKind === 'mixed'
      ? ['Too close to call on this data', 'text-krypt-warn']
      : ['Also made money on newer data', 'text-krypt-win'];
  }
  if (a.evHighCents < 0) return ['Lost money on newer data', 'text-krypt-loss'];
  return ['Could be luck', 'text-krypt-warn'];
}

/** The exits the strategies were scored with, in words. */
export function exitText(x: Record<string, unknown> | undefined): string {
  if (!x) return '';
  const n = (k: string) => Number(x[k]) || 0;
  const stop = n('crypto15m_exit_threshold'), pct = n('crypto15m_stop_loss_pct'), take = n('crypto15m_take_profit_cents');
  const parts = [
    stop > 0 && `sells if the price drops below ${Math.round(stop * 100)}¢`,
    pct > 0 && `sells if down ${Math.round(pct * 100)}%`,
    take > 0 && `takes profit at ${take}¢`,
  ].filter(Boolean);
  return parts.length ? parts.join(', ') : 'no stop, holds to the end';
}

export const entryText = (c: Record<string, unknown> | null | undefined) =>
  (c?.crypto15m_entry_style === 'taker' ? 'buys at the ask' : 'waits for its price');

// Sizing belongs to the runner (its gear panel), not to an hour slot.
const SIZE_KEYS = new Set([
  'crypto15m_order_size', 'crypto15m_sizing_mode', 'crypto15m_balance_pct',
  'crypto15m_max_loss_pct', 'crypto15m_max_concurrent',
]);
const camel = (k: string) => k.replace(/_([a-z0-9])/g, (_m, c: string) => c.toUpperCase());

/** The runner a result is saved as: always paper, always off, and trading what
 *  was scored. Exits go on the runner, where its gear panel shows and edits
 *  them; inside a slot they would silently win over that panel. */
export function optimizedRunner(res: CoinOptimizeResult, id: string): Crypto15mRunner | null {
  const schedule: Crypto15mScheduleSlot[] = res.schedule
    .filter((s) => s.winner && s.config)
    .map((s) => ({
      startHour: s.start, endHour: s.end, name: s.winner!,
      config: Object.fromEntries(Object.entries(s.config!).filter(([k]) => !SIZE_KEYS.has(k))),
    }));
  if (!schedule.length) return null;
  return {
    id, name: `${res.coin} optimized (${res.granularityH}h)`,
    coins: [res.coin], mode: 'paper', enabled: false, schedule,
    config: Object.fromEntries(Object.entries(res.execution ?? {}).map(([k, v]) => [camel(k), v])),
  };
}

function newId(): string {
  try { return crypto.randomUUID().slice(0, 8); } catch { return Math.random().toString(36).slice(2, 10); }
}

export function CoinOptimizer({ onClose, onSaveRunner }: {
  onClose: () => void;
  onSaveRunner?: (runner: Crypto15mRunner) => void;
}) {
  const [coin, setCoin] = useState('BTC');
  const [gran, setGran] = useState(4);
  const [days, setDays] = useState(30);
  const [running, setRunning] = useState(false);
  const [res, setRes] = useState<CoinOptimizeResult | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const saveRunner = () => {
    const runner = res && optimizedRunner(res, newId());
    if (!runner || !onSaveRunner) return;
    onSaveRunner(runner);
    setSaved(true);
  };

  const runOpt = async () => {
    setRunning(true); setErr(null); setSaved(false);
    try {
      const r = await window.krypt?.turbine?.optimize({ coin, granularityH: gran, sinceDays: days });
      if (r) setRes(r);
      else setErr('Backend not running — start the app to run the optimizer.');
      publishActivity(() => optimizerEvent(r));
    } catch (e) {
      setErr(userMessage(e).slice(0, 160));
    } finally {
      setRunning(false);
    }
  };

  const Chip = ({ on, onClick, children }: { on: boolean; onClick: () => void; children: React.ReactNode }) => (
    <button onClick={onClick} className={cls(
      'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
      on ? 'bg-krypt-accent/25 text-white ring-1 ring-krypt-accent/50' : 'bg-krypt-surface2 text-krypt-muted hover:text-white',
    )}>{children}</button>
  );

  const pick = res && (res.coinWinner ?? res.closest);
  const picked = !!res?.schedule.some((s) => s.winner);
  const [title, tone] = res ? verdict(res.assembled, res.dataKind) : ['', ''];

  return (
    <div className="fixed inset-0 z-[60] flex items-start justify-center overflow-y-auto bg-black/70 p-6" onClick={onClose}>
      <div className="my-4 w-full max-w-3xl rounded-lg border border-krypt-border bg-krypt-void shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center gap-3 border-b border-krypt-border px-5 py-4">
          <span className="grid h-9 w-9 place-items-center rounded-lg bg-krypt-accent/15 text-krypt-accent"><Gem className="h-5 w-5" /></span>
          <div className="flex-1">
            <div className="font-semibold text-xs first-letter:uppercase text-white">Coin Optimizer</div>
            <div className="text-xs text-krypt-muted">Tries every strategy on one coin, hour by hour. A strategy is picked only if it clearly beats luck on your older data, then it is checked on newer data.</div>
          </div>
          <button onClick={onClose} className="rounded-lg p-1.5 text-krypt-muted hover:bg-white/5 hover:text-white"><X className="h-5 w-5" /></button>
        </div>

        <div className="space-y-3 px-5 py-4">
          <div className="flex flex-wrap items-center gap-2">
            <span className="w-16 text-xs first-letter:uppercase text-krypt-dim">Coin</span>
            {COINS.map((c) => <Chip key={c} on={coin === c} onClick={() => setCoin(c)}>{c}</Chip>)}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="w-16 text-xs first-letter:uppercase text-krypt-dim">Buckets</span>
            {BUCKETS.map((b) => <Chip key={b} on={gran === b} onClick={() => setGran(b)}>{b}h</Chip>)}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="w-16 text-xs first-letter:uppercase text-krypt-dim">Window</span>
            {WINDOWS.map((w) => <Chip key={w} on={days === w} onClick={() => setDays(w)}>{w}d</Chip>)}
            <button onClick={runOpt} disabled={running} className={cls(
              'ml-auto flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors',
              running ? 'bg-krypt-surface2 text-krypt-muted' : 'bg-krypt-accent text-white hover:bg-krypt-accent/90',
            )}>
              <Play className="h-3.5 w-3.5" /> {running ? 'Sweeping… (~15s)' : `Run optimizer (${coin})`}
            </button>
          </div>

          {err && <div className="rounded-lg border border-krypt-loss/40 bg-krypt-loss/10 px-3 py-2 text-xs text-krypt-loss">{err}</div>}

          {res && (
            <div className="space-y-3 border-t border-krypt-border pt-3">
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-krypt-muted">
                <span>Tried <b className="text-white">{res.strategiesSwept}</b> strategies</span>
                {!!res.skippedBelowStop && <span>{res.skippedBelowStop} skipped (they buy below the stop price)</span>}
                <span>
                  {res.holdoutWindows
                    ? `picked on ${res.trainWindows} quarter-hours, checked on the newest ${res.holdoutWindows}`
                    : 'no newer data kept back to check on'}
                </span>
                {res.execution && <span>Exits: {exitText(res.execution)}</span>}
              </div>

              {pick && (
                <div className="rounded-lg border border-krypt-border bg-krypt-surface/40 px-3 py-2 text-xs text-krypt-muted">
                  <div>{res.coinWinner ? 'Best all day' : 'Closest, but not picked'}: <b className="text-white">{pick.name}</b></div>
                  <div>On the data it was picked from: {result(pick)}</div>
                  <div>On newer data: {pick.holdout ? result(pick.holdout) : 'not checked'}</div>
                </div>
              )}

              <div>
                <div className="mb-1.5 text-xs text-krypt-dim">Schedule (UTC)</div>
                <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-3">
                  {res.schedule.map((s) => (
                    <div key={s.bucket} className={cls(
                      'rounded-lg border px-2.5 py-1.5 text-xs',
                      s.winner ? 'border-krypt-border bg-krypt-surface/50' : 'border-dashed border-krypt-border',
                    )}>
                      <div className="font-mono text-krypt-dim">{s.bucket}–{String(s.end).padStart(2, '0')}:00</div>
                      <div className="truncate text-white" title={s.winner || ''}>{s.winner || 'Nobody picked'}</div>
                      {s.winner && (
                        <div className="text-krypt-muted">
                          <div>{entryText(s.config as Record<string, unknown>)}</div>
                          <div>Picked on: {result(s.train)}</div>
                          <div>Newer data: {s.holdout ? result(s.holdout) : 'not checked'}</div>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </div>

              {picked && (
                <div className="flex flex-wrap items-center gap-3 rounded-lg border border-krypt-border bg-krypt-surface/40 px-3 py-2 text-xs">
                  <div>
                    <div className={cls('text-sm font-semibold', tone)}>{title}</div>
                    <div className="text-krypt-muted">
                      Whole schedule on newer data: {result(res.assembled)}
                      {res.assembled.evLowCents != null && res.assembled.evHighCents != null
                        && `. Likely between ${cents(res.assembled.evLowCents)} and ${cents(res.assembled.evHighCents)}`}
                    </div>
                  </div>
                  {onSaveRunner && (saved ? (
                    <span className="ml-auto flex items-center gap-1 text-krypt-win"><Check className="h-3.5 w-3.5" /> Saved as a paper runner</span>
                  ) : (
                    <button onClick={saveRunner} className="ml-auto flex items-center gap-1.5 rounded-lg bg-krypt-accent px-3 py-1.5 text-xs font-medium text-white hover:bg-krypt-accent/90">
                      <CalendarClock className="h-3.5 w-3.5" /> Save as a paper runner
                    </button>
                  ))}
                </div>
              )}

              <div className="flex items-start gap-2 text-xs text-krypt-warn">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                {res.caveat}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
