import { useEffect, useState } from 'react';
import type { TraderConfig } from '@shared/types';
import { cls } from '../../utils/format';
import { Card } from '../common';

/** The switch that lets strategies trade, and the limits every one of them obeys. */
export function RunCard({ config }: { config: Partial<TraderConfig> | null }) {
  const live = config?.accountMode === 'live';
  const paper = !live || !!config?.scriptsPaperMode;
  const set = (patch: Partial<TraderConfig>) => void window.krypt.config.update(patch);
  return (
    <Card className="mb-5">
      <div className="flex flex-wrap items-center gap-x-8 gap-y-3">
        <div className="flex items-center gap-3">
          <Toggle
            label="Run my strategies"
            checked={!!config?.scriptsLiveEnabled}
            onChange={(v) => {
              // On paper nothing real is placed, so there is nothing to confirm.
              if (v && !paper && !window.confirm(
                'Run your strategies with real money? Every one you turned on will start placing REAL orders on your '
                + 'Kalshi account (turn on Paper mode first to only pretend).',
              )) return;
              set({ scriptsLiveEnabled: v });
            }}
          />
          <div>
            <div className="text-sm font-semibold text-white">Run my strategies</div>
            <div className="text-xs text-krypt-dim">
              {paper
                ? 'On paper: the ones you turned on trade with imaginary money.'
                : 'The ones you turned on place real orders.'}
            </div>
          </div>
        </div>
        {/* In a Paper account everything is on paper already: a second switch
            saying so only raised the question of what the first one did. */}
        {live && (
          <div className="flex items-center gap-3">
            <Toggle
              label="Paper mode"
              checked={!!config?.scriptsPaperMode}
              onChange={(v) => {
                if (!v && !confirmLeavePaperMode(config)) return;
                set({ scriptsPaperMode: v });
              }}
            />
            <div>
              <div className="text-sm font-semibold text-white">Paper mode</div>
              <div className="text-xs text-krypt-dim">Only pretend, at live prices. No real orders.</div>
            </div>
          </div>
        )}
      </div>
      <details className="mt-3 text-xs text-krypt-muted">
        <summary className="cursor-pointer select-none hover:text-white">Limits</summary>
        <div className="mt-2 flex flex-wrap items-center gap-4">
          <Rail label="Highest price" suffix="¢" value={config?.scriptMaxEntryCents ?? 97} onCommit={(v) => set({ scriptMaxEntryCents: v })} />
          <Rail label="Contracts per order" value={config?.scriptMaxContracts ?? 20} onCommit={(v) => set({ scriptMaxContracts: v })} />
          <Rail label="Open at once" value={config?.scriptMaxOpen ?? 2} onCommit={(v) => set({ scriptMaxOpen: v })} />
          <Rail label="Stop after losing $" value={config?.scriptDailyLossUsd ?? 25} onCommit={(v) => set({ scriptDailyLossUsd: v })} />
        </div>
        <p className="mt-2 text-krypt-dim">
          For each strategy. One that loses this much in a day, or hits an error, is switched off.
        </p>
      </details>
    </Card>
  );
}

function Rail({ label, value, suffix, onCommit }: {
  label: string; value: number; suffix?: string; onCommit: (v: number) => void;
}) {
  const [draft, setDraft] = useState(String(value));
  useEffect(() => { setDraft(String(value)); }, [value]);
  const commit = () => {
    // All money rails are non-negative; the backend clamps negatives to 0
    // (= OFF), so clamp here too or the UI would keep showing a negative while
    // the rail is silently disabled.
    const v = Math.max(0, Number(draft));
    if (Number.isFinite(v) && v !== value) { onCommit(v); setDraft(String(v)); }
    else setDraft(String(value));
  };
  return (
    <label className="flex items-center gap-1">
      <span>{label}</span>
      <input
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur(); }}
        className="w-14 rounded border border-krypt-border bg-krypt-void/60 px-1.5 py-0.5 text-center font-mono text-xs text-white outline-none focus:border-krypt-accent/60"
      />
      {suffix && <span>{suffix}</span>}
    </label>
  );
}

/**
 * May Paper mode be turned off? Paper first, then live, is the path this page
 * teaches, and the master switch skips its confirm while Paper mode is on.
 * So with strategies running, turning Paper off is the click that
 * starts real orders, and it went straight through with no confirm at all.
 * It gets the master switch's confirm, worded the same way.
 */
export function confirmLeavePaperMode(config: Partial<TraderConfig> | null | undefined): boolean {
  if (!config?.scriptsLiveEnabled) return true; // nothing armed: paper off places no orders
  // The app in Paper places no real order whatever this switch says.
  if (config.accountMode !== 'live') return true;
  return window.confirm(
    'Leave Paper mode? Your strategies are running: every one you turned on will start placing REAL orders on your '
    + 'Kalshi account.',
  );
}

export function Toggle({ label, checked, onChange }: { label: string; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <button
      role="switch"
      aria-label={label}
      aria-checked={checked}
      onClick={() => onChange(!checked)}
      className={cls(
        'relative h-5 w-9 shrink-0 rounded-full border transition-colors',
        checked ? 'border-krypt-accent/60 bg-krypt-accent/40' : 'border-krypt-border bg-krypt-surface2',
      )}
    >
      <span
        className={cls(
          'absolute top-0.5 h-3.5 w-3.5 rounded-full bg-white transition-all',
          checked ? 'left-[18px]' : 'left-0.5',
        )}
      />
    </button>
  );
}
