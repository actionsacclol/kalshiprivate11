import { useState } from 'react';
import type { ScriptBacktest, TraderConfig } from '@shared/types';
import { cls, fmtUsd } from '../../utils/format';
import { BacktestVerdict, edgeTone } from '../BacktestVerdict';
import { HistoryCard } from '../HistoryCard';

/** Does this script have the hook? (decide, decide_signal, supervise) */
export const has = (code: string, hook: string): boolean => new RegExp(`^def ${hook}\\(`, 'm').test(code);

/** Below about a day of quarter-hours, more prices help more than anything else. */
const FEW_WINDOWS = 96;

/** What a strategy would have done. `code` says which halves of the result mean
 *  anything: one that only follows big trades has no 15-minute result, and an
 *  empty one read as a failed test. */
export function ScriptTest({ res, busy, code, days, config, onDownloaded, held = null, heldBusy = false, onHeldBack }: {
  res: ScriptBacktest | null;
  busy: boolean;
  code: string;
  days: number;
  config: () => Partial<TraderConfig>;
  onDownloaded: () => void;
  /** The result on the held-back part, once the user asked for it. */
  held?: ScriptBacktest | null;
  heldBusy?: boolean;
  onHeldBack?: () => void;
}) {
  const crypto = has(code, 'decide');
  // Follows whose market has no result yet: they hold a place and are in no total.
  const stillOpen = res?.signalResult?.stillOpen ?? 0;
  if (busy) {
    return <div className="rounded-lg border border-krypt-border p-6 text-center text-xs text-krypt-dim">Testing it on past markets…</div>;
  }
  if (!res) {
    return (
      <div className="rounded-lg border border-dashed border-krypt-border p-6 text-center text-xs leading-relaxed text-krypt-dim">
        {crypto || has(code, 'decide_signal')
          ? 'Test it to see what it would have done on past markets, with Kalshi fees and the same limits as live.'
          : has(code, 'supervise')
            ? 'This one changes the app’s settings instead of trading, so there is nothing to test. Read the script, then turn it on.'
            : 'There is nothing to test yet: this script has no decide function. Fix the mistakes shown above first.'}
      </div>
    );
  }
  return (
    <div className="space-y-2">
      {res.scriptError && (
        <div className="rounded-lg border border-krypt-loss/40 bg-krypt-loss/10 px-3 py-2 text-xs text-krypt-loss">
          The script stopped with an error: {res.scriptError}
        </div>
      )}
      {!crypto && res.note && !res.signalResult && (
        <div className="rounded-lg border border-krypt-border p-3 text-xs leading-relaxed text-krypt-muted">{res.note}</div>
      )}
      {crypto && (
        <>
          <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-5">
            <Stat label="Trades" value={`${res.n}`} sub={`${res.windowsScanned} markets`} />
            <Stat label="Win rate" value={res.winRate != null ? `${(res.winRate * 100).toFixed(1)}%` : '—'} />
            <Stat label="Edge / contract" value={res.netEvCentsPerContract != null ? `${res.netEvCentsPerContract.toFixed(2)}¢` : '—'} tone={edgeTone(res)} />
            {/* Green or red on the verdict only, like the edge it is made of. */}
            <Stat label="Total P&L" value={res.n ? fmtUsd(res.totalPnlUsd, { sign: true }) : '—'} tone={edgeTone(res)} />
            <Stat label="Max drawdown" value={res.n ? fmtUsd(res.maxDrawdownUsd) : '—'} />
          </div>
          <BacktestVerdict res={res} />
          {Object.keys(res.byAsset).length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {Object.entries(res.byAsset).map(([a, st]) => (
                <span key={a} className="rounded bg-krypt-surface2 px-1.5 py-0.5 font-mono text-xs text-krypt-dim">
                  {a} {st.wins}/{st.n}{' '}
                  <span className="text-white">{fmtUsd(st.pnlUsd, { sign: true })}</span>
                </span>
              ))}
            </div>
          )}
          {!res.scriptError && res.heldBack && (
            <HeldBack info={res.heldBack} held={held} busy={heldBusy} onCheck={onHeldBack} />
          )}
        </>
      )}
      {res.signalResult && (
        <div className="rounded-lg border border-krypt-border bg-krypt-surface2/30 p-2">
          <div className="mb-1.5 text-xs font-semibold first-letter:uppercase text-krypt-muted">
            Big trades and fast moves it would have followed
          </div>
          <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
            <Stat
              label="Follows" value={`${res.signalResult.n}`}
              sub={stillOpen > 0
                ? `${res.signalResult.windowsScanned} signals scanned, ${stillOpen} still open`
                : `${res.signalResult.windowsScanned} signals scanned`}
            />
            <Stat label="Win rate" value={res.signalResult.winRate != null ? `${(res.signalResult.winRate * 100).toFixed(1)}%` : '—'} />
            <Stat label="Edge / contract" value={res.signalResult.netEvCentsPerContract != null ? `${res.signalResult.netEvCentsPerContract.toFixed(2)}¢` : '—'} tone={edgeTone(res.signalResult)} />
            <Stat label="Total P&L" value={res.signalResult.n ? fmtUsd(res.signalResult.totalPnlUsd, { sign: true }) : '—'} tone={edgeTone(res.signalResult)} />
          </div>
          <BacktestVerdict res={res.signalResult} />
          <ul className="mt-1.5 space-y-0.5">
            {(res.signalResult.caveats ?? []).map((c, i) => (
              <li key={i} className="text-xs leading-relaxed text-krypt-warn/70">{c}</li>
            ))}
          </ul>
        </div>
      )}
      {(res.scriptLogs?.length ?? 0) > 0 && (
        <div className="max-h-32 overflow-y-auto rounded-lg border border-krypt-border bg-krypt-void/50 p-2 font-mono text-xs text-krypt-muted">
          {res.scriptLogs!.map((l, i) => <div key={i}>{l}</div>)}
        </div>
      )}
      {crypto && !res.scriptError && res.windowsScanned < FEW_WINDOWS && (
        <HistoryCard kind="markets" days={days} config={config} onDone={onDownloaded} />
      )}
      <ul className="space-y-0.5">
        {res.caveats.map((c, i) => (
          <li key={i} className="text-xs leading-relaxed text-krypt-warn/80">{c}</li>
        ))}
      </ul>
    </div>
  );
}

const day = (iso?: string) => (iso ?? '').slice(0, 10);

/** The newest third of the data, which the test above did not read. A result
 *  that holds there was not fitted to it; checking is a deliberate click,
 *  because every version checked there makes it less of a clean test. */
function HeldBack({ info, held, busy, onCheck }: {
  info: NonNullable<ScriptBacktest['heldBack']>;
  held: ScriptBacktest | null;
  busy: boolean;
  onCheck?: () => void;
}) {
  if (!info.available) {
    return (
      <div className="rounded-lg border border-krypt-border p-2.5 text-xs leading-relaxed text-krypt-muted">
        No data was held back: this period has {info.haveQuarterHours ?? 0} quarter-hours and holding back the
        newest third needs {info.needQuarterHours ?? 90}. So nothing here says whether the result holds on data
        the strategy was not tuned on.
      </div>
    );
  }
  const looks = held?.heldBack?.looks ?? info.looks ?? 0;
  return <HeldBackCard info={info} held={held} busy={busy} onCheck={onCheck} looks={looks} />;
}

/** The check runs on a second press: the first look at this data is the only
 *  clean one, and one stray click used to spend it. */
function HeldBackCard({ info, held, busy, onCheck, looks }: Parameters<typeof HeldBack>[0] & { looks: number }) {
  const [sure, setSure] = useState(false);
  return (
    <div className="rounded-lg border border-krypt-border bg-krypt-surface2/30 p-2.5 text-xs leading-relaxed text-krypt-muted">
      <div className="mb-1 font-semibold text-white">Held-back data</div>
      <p>
        The test above ran on the older {info.workQuarterHours} quarter-hours. The newest {info.quarterHours} ({day(info.from)} to {day(info.to)}) were
        held back and not read. Check a strategy you mean to keep on them once, when you have stopped changing it.
      </p>
      {held && !held.scriptError && (
        <div className="mt-2">
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <Stat label="Trades" value={`${held.n}`} sub={`${held.windowsScanned} markets`} />
            <Stat label="Win rate" value={held.winRate != null ? `${(held.winRate * 100).toFixed(1)}%` : '—'} />
            <Stat label="Edge / contract" value={held.netEvCentsPerContract != null ? `${held.netEvCentsPerContract.toFixed(2)}¢` : '—'} tone={edgeTone(held)} />
            <Stat label="Total P&L" value={held.n ? fmtUsd(held.totalPnlUsd, { sign: true }) : '—'} tone={edgeTone(held)} />
          </div>
          {held.n === 0 && <p className="mt-2">No trades in the held-back part.</p>}
          <BacktestVerdict res={held} />
        </div>
      )}
      {held?.scriptError && (
        <p className="mt-2 text-krypt-loss">The script stopped with an error: {held.scriptError}</p>
      )}
      {looks > 1 && (
        <p className="mt-2 text-krypt-warn/80">
          {looks} versions have been checked on this held-back part. After the first, it is no longer data nobody tuned on.
        </p>
      )}
      {!held && onCheck && !sure && (
        <button
          type="button" onClick={() => setSure(true)} disabled={busy}
          className="mt-2 rounded-md border border-krypt-border px-2.5 py-1 text-xs text-white hover:border-krypt-accent disabled:opacity-50"
        >
          {busy ? 'Checking…' : 'Check on held-back data'}
        </button>
      )}
      {!held && onCheck && sure && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <span className="text-krypt-warn">Only the first look at this data is a clean one. Finished changing the strategy?</span>
          <button
            type="button" onClick={() => { setSure(false); onCheck(); }} disabled={busy}
            className="rounded-md border border-krypt-accent px-2.5 py-1 text-xs text-white disabled:opacity-50"
          >
            {busy ? 'Checking…' : 'Yes, check it now'}
          </button>
          <button type="button" onClick={() => setSure(false)} className="rounded-md border border-krypt-border px-2.5 py-1 text-xs text-krypt-muted hover:text-white">
            Not yet
          </button>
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
