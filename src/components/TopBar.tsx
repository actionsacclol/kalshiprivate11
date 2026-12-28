import { OctagonX, Pause, Play, Power, RefreshCw } from 'lucide-react';
import { useState } from 'react';
import { userMessage } from '../utils/errors';
import { useApp } from '../state/AppStateProvider';
import { useToast } from '../state/ToastProvider';
import { ModeSwitch } from './AccountModePanel';
import { ShareButton } from './common';
import { ShardStrip } from './terminal/ShardBalances';
import { cls, fmtPct, fmtUsd } from '../utils/format';
import { computeTradeWarnings } from '../utils/warnings';
import { GlassButton } from './glass/GlassButton';
import { GlassPanel } from './glass/GlassPanel';
import { GLASS_TINTS } from './glass/glassPresets';
import {
  armedEngines, isRealMoney, runningEngines, type ArmedEngine,
} from '../utils/liveEngines';
import { useBalance } from '../state/useBalance';
import { bragText } from '../utils/brag';
import type { PageId } from '../state/lastPage';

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
    // "Trading enabled" then silence read as a broken app, and "Trading
    // paused" was untrue while a strategy or the 15m engine kept going.
    const others = runningEngines(config).filter((e) => e.id !== 'bot');
    // One message: "started" and then "won't trade" were two toasts that
    // disagreed.
    const blockers = next && config
      ? computeTradeWarnings({ ...config, enableTrading: true }, account).filter((w) => w.severity === 'block')
      : [];
    if (blockers.length) {
      toast.error(`Main bot started, but it will not trade: ${blockers[0].message}`);
      return;
    }
    toast.success(next
      ? 'Main bot started. It trades only when a signal passes your settings, so it can stay quiet for a while.'
      : others.length
        ? `Main bot paused. Still running: ${others.map((e) => e.label).join(', ')}. Stop all stops everything.`
        : 'Main bot paused.');
  };
}

export function TopBar({ page }: { page?: PageId }) {
  const { config, account, backend, refresh } = useApp();
  const toast = useToast();
  const setTrading = useSetTrading();
  // Unknown is a dash, never $0.00 (utils/balance.ts).
  const bal = useBalance();
  const roi = bal.sessionRoiPct ?? bal.roiPct;

  const live = config?.accountMode === 'live';
  // In Paper nothing is signed, so a missing key is not a problem to report.
  const engine = backend.status !== 'running'
    ? { text: `Engine ${backend.status}`, dot: backend.status === 'starting' ? 'bg-krypt-warn' : 'bg-krypt-loss' }
    : live && !backend.authOk
      ? { text: 'Kalshi key needed', dot: 'bg-krypt-warn' }
      : { text: 'Engine online', dot: 'bg-krypt-win' };

  const tradingOn = !!config?.enableTrading;
  const toggle = (): Promise<void> => setTrading(!tradingOn);
  // Pause stops only the main bot; this says what else is still spending.
  const realMoney = isRealMoney(config) ? armedEngines(config) : [];

  const restart = async (): Promise<void> => {
    toast.info('Restarting backend…');
    await window.krypt.backend.restart();
    setTimeout(() => void refresh.backend(), 1000);
  };

  // ShardStrip draws only with cash on two or more exchanges.
  const split = Object.keys(account?.shardCash ?? {}).length >= 2;

  return (
    <GlassPanel
      preset="chrome"
      display="flex"
      tint={GLASS_TINTS.chrome}
      className="z-20 shrink-0 items-center gap-4 border-b border-krypt-border px-6 py-2.5"
    >
      {/* With the strip on the right this side is the switch and a dot, and
          the strip's chips are what gives when the window is narrow. */}
      <div className={cls('flex items-center gap-3', split ? 'shrink-0' : 'min-w-0')}>
        <ModeSwitch />
        <span className="flex items-center gap-1.5 whitespace-nowrap text-xs text-krypt-muted" title={engine.text}>
          <span className={cls('h-1.5 w-1.5 shrink-0 rounded-full', engine.dot)} />
          {/* With cash on more than one exchange the strip on the right takes
              about 310px. Under 1536px these words and the pill beside them
              then ran under it (measured at the default 1380px window: 246px
              needed, 140 left). The dot keeps the state, the words are its
              tooltip, and the sidebar shows the red list at every width.
              They come back at 1800px, not 1536: at 1536 they and the word
              Restart took the room of one exchange's chip, so a wider window
              showed less cash than a narrower one (measured 2026-12-27). */}
          <span className={cls(split && 'hidden min-[1800px]:inline')}>{engine.text}</span>
        </span>
        {/* Small windows: the sidebar shows the same red list, always. */}
        <LiveEnginesPill engines={realMoney} className={split ? 'hidden min-[1800px]:inline-flex' : 'hidden xl:inline-flex'} />
      </div>

      <div className="ml-auto flex min-w-0 items-center gap-2">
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
        <div className="hidden shrink-0 items-center gap-5 px-3 md:flex" data-tour="wallet">
          <Stat label="Balance" value={fmtUsd(bal.totalUsd)} title={bal.why ?? undefined} />
          <Stat
            label="Session P&L"
            value={fmtUsd(bal.sessionPnlUsd, { sign: true })}
            color={bal.sessionPnlUsd === null ? 'text-krypt-dim'
              : bal.sessionPnlUsd >= 0 ? 'text-krypt-win' : 'text-krypt-loss'}
            title={bal.why ?? (roi === null ? undefined : `${fmtPct(roi)} ROI`)}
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
          aria-label="Restart engine"
          title="Restart the trading engine (the background part of the app that talks to Kalshi)"
        >
          <RefreshCw className="h-4 w-4" />
          {/* With the strip, the word costs an exchange its chip at 1380px. */}
          <span className={split ? 'hidden min-[1800px]:inline' : 'hidden xl:inline'}>Restart</span>
        </GlassButton>

        <StopAllButton />

        <GlassButton
          onClick={toggle}
          // AI Agents has its own bright "do this next" button, and this one
          // starts the main bot, not the user's AI.
          variant={tradingOn || page === 'aiAgents' ? 'default' : 'primary'}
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
 *  this is the switch for "stop everything that trades by itself". Always in
 *  the bar (disabled while nothing runs): it used to appear and vanish, which
 *  moved the balance sideways and hid the one button a user looks for before
 *  trusting the app with money. Never a confirm — stopping is the safe
 *  direction. Resuming is per engine, on purpose (see shared/stopAll). */
export function StopAllButton() {
  const { config } = useApp();
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const running = runningEngines(config);
  const idle = running.length === 0;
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
      toast.success(`Stopped: ${running.map((e) => e.label).join(', ')}. `
        + 'Open positions stay open and resting orders stay on the book. Turn each engine back on from its own page.'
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
      disabled={busy || idle}
      variant="danger"
      title={idle ? 'Nothing is trading by itself right now.' : 'Stop every engine that trades by itself:\n'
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
        'inline-flex min-w-0 items-center gap-1.5 self-center truncate rounded-full border border-krypt-loss/60 bg-krypt-loss/15 px-2 py-0.5 text-xs font-semibold capitalize text-krypt-loss',
        className,
      )}
    >
      <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-krypt-loss" />
      <span className="truncate">LIVE · {engines.map((e) => e.short).join(' · ')}</span>
    </span>
  );
}

function Stat({
  label, value, color, title,
}: { label: string; value: string; color?: string; title?: string }) {
  return (
    <div className="flex flex-col items-end leading-tight" title={title}>
      <span className="whitespace-nowrap text-xs first-letter:uppercase text-krypt-muted">
        {label}
      </span>
      <span className={cls('font-mono text-sm tabular-nums', color || 'text-white')}>
        {value}
      </span>
    </div>
  );
}
