import { startTransition, useEffect, useRef, useState } from 'react';
import { Share2 } from 'lucide-react';
import { useApp } from '../state/AppStateProvider';
import { cls } from '../utils/format';
import { GlassPanel } from './glass/GlassPanel';
import { GlassLens } from './glass/GlassSegmented';
import { GLASS_TINTS } from './glass/glassPresets';
import { useGlideLens } from './glass/useGlideLens';
import { KryptSprite } from './KryptSprite';
import { FlexStatsCard } from './FlexStatsCard';
import { armedEngines, isRealMoney, runningEngines } from '../utils/liveEngines';
import { navTourId } from './tour/tourSteps';
import { NAV_SECTIONS, sectionOf } from './nav';
import type { PageId } from '../state/lastPage';

export function Sidebar({ page, setPage }: { page: PageId; setPage: (p: PageId) => void }) {
  const { config } = useApp();
  const [showStats, setShowStats] = useState(false);
  const current = sectionOf(page);
  const real = isRealMoney(config);

  // The pill glides at once; the page renders as a transition, so a heavy page
  // mounting cannot freeze the glide halfway.
  const navRef = useRef<HTMLElement>(null);
  const pillRef = useRef<HTMLDivElement | null>(null);
  const [lensKey, setLensKey] = useState(current.id);
  useEffect(() => { setLensKey(current.id); }, [current.id]);
  useGlideLens(navRef, pillRef, lensKey, 'y');

  // A backdrop-filter makes its element the containing block for `fixed`
  // descendants, so the stats card renders as a SIBLING of the glass, or it
  // would lay its full-screen overlay out inside this column.
  return (
    <>
    <GlassPanel
      preset="chrome"
      tint={GLASS_TINTS.chrome}
      className="h-full w-52 shrink-0 border-r border-krypt-border"
    >
    <aside className="flex h-full w-full flex-col">
      <div className="flex shrink-0 items-center gap-2 px-4 pb-3 pt-4">
        <KryptSprite size={32} title="Krypt" />
        <span className="text-sm font-semibold text-white">Krypt Trader</span>
      </div>

      <nav ref={navRef} aria-label="Main" className="relative flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto px-2 py-1">
        {NAV_SECTIONS.map((s) => {
          const active = s.id === lensKey;
          const target = s.pages[0].id;
          return (
            <button
              key={s.id}
              data-glass-key={s.id}
              onClick={() => { setLensKey(s.id); startTransition(() => setPage(target)); }}
              data-tour={navTourId(target)}
              aria-current={s === current ? 'page' : undefined}
              className={cls(
                'relative z-[1] flex shrink-0 items-center gap-3 rounded-xl px-3 py-2 text-sm transition-colors',
                active
                  ? 'font-medium text-white'
                  : 'text-krypt-muted hover:bg-white/[0.04] hover:text-white',
              )}
            >
              <s.icon className={cls('h-4 w-4', active && 'text-krypt-accent')} />
              {s.label}
            </button>
          );
        })}
        <GlassLens lensRef={pillRef} radius={12} />
      </nav>

      <div className="shrink-0 border-t border-krypt-border px-4 py-3">
        <button
          onClick={() => setShowStats(true)}
          className="mb-3 flex items-center gap-2 text-xs text-krypt-muted transition-colors hover:text-white"
          title="Open your shareable stats card"
        >
          <Share2 className="h-3.5 w-3.5" /> Krypt Stats
        </button>
        {/* Which book every number in the app is from. Always on screen, so
            nobody reads a paper balance as money. */}
        <div
          data-testid="account-mode-pill"
          title={real
            ? 'LIVE: your real Kalshi account. Orders spend real money.'
            : 'PAPER: Kalshi’s real prices, imaginary money. Nothing here can send a real order.'}
          className={cls('text-sm font-medium', real ? 'text-krypt-loss' : 'text-white')}
        >
          {real ? 'Live account' : 'Paper account'}
        </div>
        <div className="mt-0.5 flex text-xs text-krypt-muted" data-tour="engine-status">
          <EngineStatus />
        </div>
      </div>
    </aside>
    </GlassPanel>
    {showStats && <FlexStatsCard onClose={() => setShowStats(false)} />}
    </>
  );
}

/**
 * The one-line status, read from every arm switch rather than the main bot's
 * alone. It used to say PAUSED whenever auto-trading was off, while the
 * agents, scripts, 15m runners or the perps farmer could still be placing
 * real orders: the one status visible on every page, saying the opposite of
 * what was happening.
 *
 * In Paper it lists what runs, not what is armed: agents on practice money
 * never count as armed, so it said PAUSED while they were trading.
 */
export function EngineStatus() {
  const { config } = useApp();
  const real = isRealMoney(config);
  const engines = real ? armedEngines(config) : runningEngines(config);
  if (!engines.length) return <span>PAUSED</span>;
  return (
    <span
      title={`${real ? 'Armed with REAL money' : 'Armed on paper (imaginary money)'}:\n${engines.map((e) => `• ${e.label}`).join('\n')}`}
      className={cls('min-w-0 truncate font-medium', real ? 'text-krypt-loss' : 'text-krypt-warn')}
    >
      {real ? 'LIVE' : 'PAPER'} · {engines.map((e) => e.short).join(' · ')}
    </span>
  );
}
