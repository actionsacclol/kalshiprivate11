import { useState } from 'react';
import { FlaskConical } from 'lucide-react';
import type { Crypto15mBacktest } from '@shared/types';
import { cls, fmtUsd } from '../utils/format';
import { backtestEvent, publishActivity } from '../state/activity';
import { userMessage } from '../utils/errors';
import { BacktestVerdict, edgeTone } from './BacktestVerdict';

/** "Test this strategy on my data" — replays the CURRENT saved 15m config
 * through the live entry gates over the app's own recorded ticks. The number
 * users see is what the engine would actually have traded, fees included. */
export function BacktestPanel() {
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState<Crypto15mBacktest | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const run = async () => {
    setBusy(true);
    setErr(null);
    try {
      const r = await window.krypt.crypto15m.backtest({ sinceDays: 60 });
      setRes(r);
      if (!r) setErr('Engine not running — start the app backend first.');
      publishActivity(() => backtestEvent('15m', 'current settings', 60, r));
    } catch (e: any) {
      setErr(userMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-3 rounded-lg border border-krypt-border bg-krypt-surface2/40 p-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-sm font-semibold text-white">Test this strategy on my data</div>
          <p className="mt-0.5 text-xs leading-relaxed text-krypt-dim">
            Replays your current 15m settings (direction mode, thresholds, custom rules) through the
            <span className="text-white"> live entry, order and exit rules</span> over every market this app has
            recorded and seen settle, with Kalshi fees and your open-position limit.
          </p>
        </div>
        <button
          onClick={() => void run()}
          disabled={busy}
          className="inline-flex shrink-0 items-center gap-2 rounded-md border border-krypt-accent/40 bg-krypt-accent/10 px-3 py-1.5 text-xs text-krypt-accent transition-colors hover:bg-krypt-accent/20 disabled:opacity-50"
        >
          <FlaskConical className="h-3.5 w-3.5" />
          {busy ? 'Replaying…' : 'Run backtest'}
        </button>
      </div>
      {err && <p className="mt-2 text-xs text-krypt-loss">{err}</p>}
      {res && (
        <div className="mt-3">
          <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-5">
            <Stat label="Trades" value={`${res.n}`} sub={`${res.windowsScanned} windows scanned`} />
            <Stat label="Win rate" value={res.winRate != null ? `${(res.winRate * 100).toFixed(1)}%` : '—'} />
            <Stat
              label="Edge / contract" value={res.netEvCentsPerContract != null ? `${res.netEvCentsPerContract.toFixed(2)}¢` : '—'}
              tone={edgeTone(res)}
            />
            <Stat
              label={`Total @ ${res.contracts} lots`} value={res.n ? fmtUsd(res.totalPnlUsd, { sign: true }) : '—'}
              tone={edgeTone(res)}
            />
            <Stat label="Max drawdown" value={res.n ? fmtUsd(res.maxDrawdownUsd) : '—'} tone={res.n && res.maxDrawdownUsd < 0 ? 'bad' : undefined} />
          </div>
          <BacktestVerdict res={res} />
          {Object.keys(res.byAsset).length > 0 && (
            <div className="mt-2 flex flex-wrap gap-1.5">
              {Object.entries(res.byAsset).map(([a, st]) => (
                <span key={a} className="rounded bg-krypt-surface2 px-1.5 py-0.5 font-mono text-xs text-krypt-dim">
                  {a} {st.wins}/{st.n} <span className="text-white">{fmtUsd(st.pnlUsd, { sign: true })}</span>
                </span>
              ))}
            </div>
          )}
          <ul className="mt-2 space-y-0.5">
            {res.caveats.map((c, i) => (
              <li key={i} className="text-xs leading-relaxed text-krypt-warn/80">⚠ {c}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function Stat({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: 'good' | 'bad' }) {
  return (
    <div className="rounded-lg bg-krypt-surface2/60 p-2">
      <div className="text-xs first-letter:uppercase text-krypt-dim">{label}</div>
      <div className={cls('font-mono text-sm', tone === 'good' ? 'text-krypt-win' : tone === 'bad' ? 'text-krypt-loss' : 'text-white')}>{value}</div>
      {sub && <div className="text-xs text-krypt-dim">{sub}</div>}
    </div>
  );
}
