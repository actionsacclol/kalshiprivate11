import { OctagonX, Pause, Play, Power, RefreshCw } from 'lucide-react';
import { useState } from 'react';
import { userMessage } from '../utils/errors';
import { useApp } from '../state/AppStateProvider';
import { useToast } from '../state/ToastProvider';
import { ShareButton } from './common';
import { ShardStrip } from './terminal/ShardBalances';
import { cls, fmtPct, fmtUsd } from '../utils/format';
import { computeTradeWarnings } from '../utils/warnings';
import { GlassPanel } from './glass/GlassPanel';
import { GlassButton } from './glass/GlassButton';
import { GLASS_TINTS } from './glass/glassPresets';
import {
  armedEngines, isRealMoney, runningEngines, type ArmedEngine,
} from '../utils/liveEngines';
import { useBalance } from '../state/useBalance';
import { bragText } from '../utils/brag';

/**
 * Turn the main bot on or off — the one path for every control that does it.
 *
 * The Settings "Auto-trading enabled" switch used to write the config
 * directly, which skipped both rails this keeps: the production confirm, and
 * `trading.setEnabled`'s report that the backend never confirmed the change (a
 * wedged backend keeps trading on the OLD setting while the UI shows the new).
 */
export function useSetTrading(): (next: boolean) => Promise<void> {
  const { config, account } = useApp();
  const toast = useToast();
  return async (next: boolean): Promise<void> => {
    if (next && config?.accountMode === 'live' && !window.confirm(
      'Start auto-trading LIVE?\n\nThe bot will place REAL-money orders on your Kalshi account.',
    )) return;
    const r = await window.krypt.trading.setEnabled(next);
    if (!r.ok) {
      toast.error(r.message || 'Failed to toggle trading');
      return;
    }
    toast.success(next ? 'Trading enabled' : 'Trading paused');
    if (next && config) {
      const blockers = computeTradeWarnings({ ...config, enableTrading: true }, account)
        .filter((w) => w.severity === 'block');
      if (blockers.length) toast.error(`Won't trade: ${blockers[0].message}`);
    }
  };
}

export function TopBar() {
  const { config, account, backend, refresh } = useApp();
  const toast = useToast();
  const setTrading = useSetTrading();
  // Unknown is a dash, never $0.00 (utils/balance.ts).
  const bal = useBalance();
  const roi = bal.sessionRoiPct ?? bal.roiPct;

  const tradingOn = !!config?.enableTrading;
  const toggle = (): Promise<void> => setTrading(!tradingOn);
  // Pause stops only the main bot; this says what else is still spending.
  const realMoney = isRealMoney(config) ? armedEngines(config) : [];

  const restart = async (): Promise<void> => {
    toast.info('Restarting backend…');
    await window.krypt.backend.restart();
    setTimeout(() => void refresh.backend(), 1000);
  };

  return (
    // Live glass (was a plain backdrop-blur, which already made this the
    // containing block for fixed descendants — ShardStrip portals for that
    // reason, so nothing changes for it here).
    <GlassPanel
      preset="chrome"
      display="flex"
      tint={GLASS_TINTS.chrome}
      className="z-20 shrink-0 items-center gap-4 border-b border-white/[0.06] px-6 py-3"
    >
      <div className="flex items-baseline gap-2">
        <h1 className="glass-title text-lg font-semibold">
          {config?.accountMode === 'live' ? 'Live Trading' : 'Paper Trading'}
        </h1>
        <span className="text-xs text-krypt-muted">
          · {backend.status === 'running' ? 'Engine online' : `Engine ${backend.status}`}
        </span>
        <LiveEnginesPill engines={realMoney} />
      </div>

      <div className="ml-auto flex items-center gap-2">
        {/* Cash by exchange, always on screen. `totalUsd` beside this is money
            the ACCOUNT has; the split is money a given order can actually
            spend, because Kalshi allocates collateral per exchange and never
            rebalances it for retail. null = we do not know the split (no
            successful balance read yet, or a key with no breakdown) — render
            nothing rather than a confident $0.00. */}
        {account?.shardCash && (
          <ShardStrip
            shards={Object.entries(account.shardCash).map(([idx, sh]) => ({
              index: Number(idx), name: sh.name, cashUsd: sh.cashUsd,
            }))}
            transferUrl={account.shardTransferUrl ?? ''}
            onDone={() => void refresh.account()}
          />
        )}
        <div className="hidden items-center gap-3 px-3 md:flex">
          <Stat label="Balance" value={fmtUsd(bal.totalUsd)} title={bal.why ?? undefined} />
          <Stat
            label="Session P&L"
            value={fmtUsd(bal.sessionPnlUsd, { sign: true })}
            color={bal.sessionPnlUsd === null ? 'text-krypt-dim'
              : bal.sessionPnlUsd >= 0 ? 'text-krypt-win' : 'text-krypt-loss'}
            title={bal.why ?? undefined}
          />
          <Stat
            label="ROI"
            value={fmtPct(roi)}
            color={roi === null ? 'text-krypt-dim' : roi >= 0 ? 'text-krypt-win' : 'text-krypt-loss'}
            title={bal.why ?? undefined}
          />
          {bal.known && (
            <ShareButton
              size="xs"
              text={bragText(
                `Krypt Trader: ${fmtUsd(bal.totalUsd)} balance`
                + (bal.sessionPnlUsd !== null ? ` · ${fmtUsd(bal.sessionPnlUsd, { sign: true })} this session` : '')
                + (roi !== null ? ` · ${fmtPct(roi)} ROI` : '')
                + '. Free Kalshi auto-trader by @YuhgoSlavia · krypt.cc/tools/trader',
                config?.accountMode === 'live',
              )}
            />
          )}
        </div>

        <GlassButton
          onClick={restart}
          title="Restart the trading engine (the background part of the app that talks to Kalshi)"
        >
          <RefreshCw className="h-4 w-4" />
          Restart
        </GlassButton>

        <StopAllButton />

        <GlassButton
          onClick={toggle}
          variant={tradingOn ? 'danger' : 'primary'}
          className="min-w-[120px]"
          data-tour="trading-toggle"
        >
          {tradingOn ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
          {tradingOn ? 'Pause' : 'Start Trading'}
          {!backend.authOk && (
            <Power className="ml-1 h-3 w-3 opacity-60" />
          )}
        </GlassButton>
      </div>
    </GlassPanel>
  );
}

/** Every engine off in one click. Pause beside it stops only the main bot;
 *  this is the switch for "stop everything that trades by itself". Shown
 *  only while something is running, and never a confirm — stopping is the
 *  safe direction. Resuming is per engine, on purpose (see shared/stopAll). */
export function StopAllButton() {
  const { config } = useApp();
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const running = runningEngines(config);
  if (!running.length) return null;
  const stop = async (): Promise<void> => {
    setBusy(true);
    try {
      // Main applies it and says whether the engine confirmed: a success toast
      // over a backend still trading on the old settings is the one thing
      // this button must never show.
      const r = await window.krypt.trading.stopAll();
      if (!r.ok) {
        toast.error(r.message || 'Stop all was not confirmed by the engine. Press Restart to re-sync.');
        return;
      }
      toast.success(`Stopped: ${running.map((e) => e.label).join(', ')}. Turn each back on from its own page.`
        + (r.message ? ` ${r.message}.` : ''));
    } catch (e) {
      toast.error(userMessage(e, 'Failed to stop everything'));
    } finally {
      setBusy(false);
    }
  };
  return (
    <GlassButton
      onClick={() => void stop()}
      disabled={busy}
      variant="danger"
      title={'Stop every engine that trades by itself:\n'
        + `${running.map((e) => `• ${e.label}`).join('\n')}\n\n`
        + 'Open positions are not sold and resting orders stay on the book '
        + '(cancel them from My Book). Agents can no longer trade, including exits, '
        + 'or turn engines back on; the 15m engine keeps managing what it already holds.'}
    >
      <OctagonX className="h-4 w-4" />
      Stop all
    </GlassButton>
  );
}

/** A red LIVE pill naming every engine armed with real money, e.g.
 *  "LIVE · 15m · agents · scripts", with the details in its tooltip. Nothing
 *  at all when none is: in Paper, or with every arm off. */
export function LiveEnginesPill({ engines, className }: { engines: ArmedEngine[]; className?: string }) {
  if (!engines.length) return null;
  return (
    <span
      role="status"
      title={`Armed with REAL money:\n${engines.map((e) => `• ${e.label}`).join('\n')}`}
      className={cls(
        'inline-flex min-w-0 items-center gap-1.5 self-center truncate rounded-full border border-krypt-loss/60 bg-krypt-loss/15 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-krypt-loss shadow-[0_0_12px_-3px_rgba(239,68,68,0.7)]',
        className,
      )}
    >
      <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-krypt-loss" />
      <span className="truncate">LIVE · {engines.map((e) => e.short).join(' · ')}</span>
    </span>
  );
}

function Stat({
  label, value, color, title,
}: { label: string; value: string; color?: string; title?: string }) {
  return (
    <div className="flex flex-col items-end leading-tight" title={title}>
      <span className="text-[10px] uppercase tracking-wider text-krypt-muted">
        {label}
      </span>
      <span className={cls('font-mono text-sm tabular-nums', color || 'text-white')}>
        {value}
      </span>
    </div>
  );
}
