import { startTransition, useEffect, useRef, useState } from 'react';
import { ChevronRight, FlaskConical, LayoutGrid,
  Activity, BarChart3, Bitcoin, BookOpen, Bot, Briefcase, Code2, Folder, Info, KeyRound,
  LayoutDashboard, ListChecks, Orbit, Settings, Share2, ShieldCheck, Sparkles,
  Smartphone, Terminal, TrendingUp, Wallet,
} from 'lucide-react';
import { useApp } from '../state/AppStateProvider';
import { cls, fmtUsd } from '../utils/format';
import { KryptSprite } from './KryptSprite';
import { FlexStatsCard } from './FlexStatsCard';
import { MultiRunPanel } from './MultiRunPanel';
import { GlassPanel } from './glass/GlassPanel';
import { GlassLens } from './glass/GlassSegmented';
import { useGlideLens } from './glass/useGlideLens';
import { GLASS_TINTS } from './glass/glassPresets';
import { armedEngines, isRealMoney } from '../utils/liveEngines';
import { useBalance } from '../state/useBalance';
import { navTourId } from './tour/tourSteps';
import type { PageId } from '../App';

type NavItem = {
  id: PageId;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
};

/** The front door. The user's own AI agents (Claude Code, Cursor, Codex,
 *  Autopilot) reading markets, committing forecasts and trading on paper —
 *  and the hub where they are seen working — come first, because that is the
 *  part of the app with a scoreboard behind it. The bundled heuristic
 *  strategies below have no proven edge. */
const AGENTS_NAV: NavItem[] = [
  { id: 'aiAgents', label: 'AI Agents', icon: Bot },
  { id: 'visualizer', label: 'Agent Hub', icon: Orbit },
];

/** The manual side. Kept in its own group because it answers a different
 *  question from everything else in the app: not "what is the bot doing" but
 *  "what is going on, and what should I do about it". */
const TERMINAL_NAV: NavItem[] = [
  { id: 'terminal', label: 'Terminal', icon: Terminal },
  { id: 'terminalPortfolio', label: 'My Book', icon: Wallet },
  { id: 'remote', label: 'Remote', icon: Smartphone },
];

/** The bot. Split from SYSTEM_NAV so either can fold away: 20 items, the
 *  mascot and the wallet do not fit a laptop-height window, and a column that
 *  cannot scroll clips whatever is at the bottom — which was the wallet. */
const ENGINE_NAV: NavItem[] = [
  { id: 'dashboard', label: 'Dashboard', icon: LayoutDashboard },
  { id: 'strategies', label: 'Strategies', icon: Sparkles },
  { id: 'positions', label: 'Positions', icon: Briefcase },
  { id: 'signals', label: 'Signals', icon: Activity },
  { id: 'crypto15m', label: '15m Crypto', icon: Bitcoin },
  { id: 'perps', label: 'Perpetuals', icon: TrendingUp },
  { id: 'scripts', label: 'Scripts', icon: Code2 },
  { id: 'backtest', label: 'Backtest', icon: FlaskConical },
  { id: 'history', label: 'History', icon: BarChart3 },
  { id: 'profiles', label: 'Profiles', icon: Folder },
];

const SYSTEM_NAV: NavItem[] = [
  { id: 'settings', label: 'Settings', icon: Settings },
  { id: 'api', label: 'API Keys', icon: KeyRound },
  { id: 'logs', label: 'Logs', icon: ListChecks },
  { id: 'privacy', label: 'Privacy', icon: ShieldCheck },
  { id: 'guide', label: 'Guide', icon: BookOpen },
  { id: 'about', label: 'About', icon: Info },
];

type GroupId = 'agents' | 'manual' | 'engine' | 'system';

/** Exported for the tour's test: its stops must follow this order, so a tab
 *  added here without one fails the suite rather than going unexplained. */
export const NAV_GROUPS: { id: GroupId; label: string; items: NavItem[] }[] = [
  { id: 'agents', label: 'Agents', items: AGENTS_NAV },
  { id: 'manual', label: 'Manual', items: TERMINAL_NAV },
  { id: 'engine', label: 'Automation', items: ENGINE_NAV },
  { id: 'system', label: 'System', items: SYSTEM_NAV },
];

// Which groups the user folded. A per-viewer convenience only, so storage
// failing (private profile, cleared data) just means everything starts open.
const FOLD_KEY = 'krypt.sidebar.folded';

function readFolded(): GroupId[] {
  try {
    const v = JSON.parse(localStorage.getItem(FOLD_KEY) ?? '[]');
    return Array.isArray(v) ? v : [];
  } catch {
    return [];
  }
}

interface SidebarProps {
  page: PageId;
  setPage: (p: PageId) => void;
}

export function Sidebar({ page, setPage }: SidebarProps) {
  const { config, backend } = useApp();
  const bal = useBalance();
  const [showStats, setShowStats] = useState(false);
  const [showMultiRun, setShowMultiRun] = useState(false);
  const runnerCount = (config?.crypto15mRunners ?? []).filter((r) => r.enabled).length;
  const [folded, setFolded] = useState<GroupId[]>(readFolded);

  const toggle = (g: GroupId): void => {
    const next = folded.includes(g) ? folded.filter((x) => x !== g) : [...folded, g];
    setFolded(next);
    try { localStorage.setItem(FOLD_KEY, JSON.stringify(next)); } catch { /* convenience only */ }
  };

  // The active-page pill: one live-glass lens that glides between nav items
  // (motion values, no re-render per frame) instead of each item lighting
  // its own background. It lives inside the nav's scroll content, so it
  // scrolls with the item it marks.
  const navRef = useRef<HTMLElement>(null);
  const pillRef = useRef<HTMLDivElement | null>(null);
  // The pill follows its own key, set synchronously on click, while the page
  // swap itself renders as a transition. Mounting a heavy page is 100-200 ms
  // of React work; done urgently it froze the first frames of the glide, so
  // the lens teleported instead of flowing. As a transition React yields
  // between units of work and the glide's frames keep coming.
  const [lensKey, setLensKey] = useState<PageId>(page);
  useEffect(() => { setLensKey(page); }, [page]);
  const go = (id: PageId): void => {
    setLensKey(id);
    startTransition(() => setPage(id));
  };
  useGlideLens(navRef, pillRef, lensKey, 'y', [folded.join(',')]);

  // The panel is live glass, and a backdrop-filter makes its element the
  // containing block for `fixed` descendants — so the two full-screen modals
  // this sidebar opens render as SIBLINGS of the glass, not inside it, or
  // they would lay themselves out inside a 240px column.
  return (
    <>
    <GlassPanel
      preset="chrome"
      display="block"
      tint={GLASS_TINTS.chrome}
      className="h-full w-60 shrink-0 border-r border-white/[0.06]"
    >
    <aside className="flex h-full w-full flex-col">
      <div className="shrink-0 px-4 py-3">
        <div className="flex items-center gap-2">
          <KryptSprite size={38} title="Krypt" />
          <div>
            <div className="font-pixel text-[10px] uppercase tracking-[0.18em] text-white/90">
              Krypt
            </div>
            <button
              onClick={() => setShowStats(true)}
              className="group flex items-center gap-1 text-xs text-krypt-muted transition-colors hover:text-white"
              title="Open your shareable stats card"
            >
              <Share2 className="h-3 w-3 text-krypt-purple opacity-80 transition-opacity group-hover:opacity-100" />
              <span className="underline-offset-2 group-hover:underline">Krypt Stats</span>
            </button>
          </div>
          <button
            onClick={() => setShowMultiRun(true)}
            title="Multi-Run — run different 15m strategies on different coins at once"
            className="relative ml-auto grid h-8 w-8 place-items-center rounded-lg border border-white/10 bg-gradient-to-b from-white/[0.08] to-white/[0.02] text-krypt-muted shadow-[inset_0_1px_0_rgba(255,255,255,0.08)] transition-all hover:border-krypt-purple/50 hover:text-white hover:shadow-[0_0_16px_-4px_rgba(168,85,247,0.7)] active:scale-90"
          >
            <LayoutGrid className="h-4 w-4" />
            {runnerCount > 0 && (
              <span className="absolute -right-1 -top-1 grid h-4 min-w-4 place-items-center rounded-full bg-krypt-purple px-1 text-[9px] font-bold text-white shadow">
                {runnerCount}
              </span>
            )}
          </button>
        </div>
      </div>

      {/* The ONLY region that scrolls. Header above and visualizer + wallet
          below are pinned, so the balance can never be pushed off screen
          however many pages the nav grows to. */}
      <nav ref={navRef} className="relative flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto px-2 pb-2">
        {NAV_GROUPS.map((g, i) => {
          // A folded group still shows the page you are on, so folding never
          // hides where you are.
          const open = !folded.includes(g.id);
          const items = open ? g.items : g.items.filter((it) => it.id === page);
          return (
            <div key={g.id} className={cls('flex flex-col gap-0.5', i > 0 && 'mt-2')}>
              <button
                onClick={() => toggle(g.id)}
                className="group flex items-center gap-1 px-3 pb-0.5 pt-1 text-[9px] font-semibold uppercase tracking-[0.18em] text-krypt-dim hover:text-krypt-muted"
                title={open ? `Collapse ${g.label}` : `Expand ${g.label}`}
              >
                <ChevronRight className={cls('h-3 w-3 transition-transform', open && 'rotate-90')} />
                {g.label}
                {!open && (
                  <span className="ml-auto font-mono normal-case tracking-normal">{g.items.length}</span>
                )}
              </button>
              {items.map(({ id, label, icon: Icon }) => (
                <NavButton
                  key={id} id={id} label={label} Icon={Icon}
                  active={lensKey === id} onClick={() => go(id)}
                />
              ))}
            </div>
          );
        })}

        {/* Idle mascot in the sidebar's spare space. Only on windows tall
            enough to have spare space — below that it was the thing pushing
            the wallet out of view. */}
        <div className="relative hidden min-h-0 flex-1 select-none items-end justify-center pb-3 pt-2 [@media(min-height:960px)]:flex">
          <div className="pointer-events-none absolute bottom-2 h-3 w-16 rounded-[100%] bg-krypt-pink/25 blur-md" />
          <KryptSprite size={72} pet title="krypt" className="relative" />
        </div>
        <GlassLens lensRef={pillRef} />
      </nav>

      {/* The Agent Hub used to be a pinned button here; it lives in the
          AGENTS group now, next to the page that connects the agents it
          shows. */}
      <div className="shrink-0 border-t border-white/[0.06] px-3 py-2" data-tour="wallet">
        {/* Nested live glass: inside the sidebar's own glass it refracts the
            panel above it rather than the aurora, but the rim + sheen are what
            make the balance read as an object you could pick up. */}
        <GlassPanel preset="card" tint={GLASS_TINTS.card} className="rounded-xl px-3 py-2">
          <div className="flex items-center gap-2 text-xs text-krypt-muted">
            <Wallet className="h-3.5 w-3.5" />
            <span className="uppercase tracking-wider">Wallet</span>
            {/* Which book every number here is: the paper account or the real
                one. Always on screen, so nobody reads a paper balance as money. */}
            <span
              data-testid="account-mode-pill"
              title={isRealMoney(config)
                ? 'LIVE: your real Kalshi account. Orders spend real money.'
                : 'PAPER: Kalshi’s real prices, imaginary money. Nothing here can send a real order.'}
              className={cls(
                'ml-auto rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider',
                isRealMoney(config)
                  ? 'border border-krypt-loss/50 bg-krypt-loss/15 text-krypt-loss'
                  : 'border border-krypt-purple/50 bg-krypt-purple/15 text-krypt-purple',
              )}
            >
              {isRealMoney(config) ? 'live' : 'paper'}
            </span>
          </div>
          <div
            className="mt-0.5 font-mono text-lg leading-tight tabular-nums text-white [text-shadow:0_0_18px_rgba(168,85,247,0.35)]"
            title={bal.why ?? undefined}
            data-testid="wallet-total"
          >
            {fmtUsd(bal.totalUsd)}
          </div>
          <div className="text-[11px] text-krypt-dim">
            {bal.known
              ? <>cash {fmtUsd(bal.cashUsd)} · port {fmtUsd(bal.portfolioUsd)}</>
              : <span title={bal.why ?? undefined}>balance unknown</span>}
          </div>
          <div className="mt-1 flex items-center justify-between gap-2 text-[11px] text-krypt-muted" data-tour="engine-status">
            <EngineStatus />
            <span className={cls(
              'h-1.5 w-1.5 shrink-0 rounded-full',
              backend.status === 'running' ? 'bg-krypt-win shadow-[0_0_8px_currentColor] text-krypt-win' : 'bg-krypt-warn',
            )} />
          </div>
        </GlassPanel>
      </div>
    </aside>
    </GlassPanel>

    {showStats && <FlexStatsCard onClose={() => setShowStats(false)} />}
    {showMultiRun && <MultiRunPanel onClose={() => setShowMultiRun(false)} />}
    </>
  );
}

/**
 * The wallet card's one-line status, read from every arm switch rather than
 * the main bot's alone. It used to say PAUSED whenever auto-trading was off,
 * while the agents, scripts, 15m runners or the perps farmer could still be
 * placing real orders — the one status visible on every page, saying the
 * opposite of what was happening.
 */
export function EngineStatus() {
  const { config } = useApp();
  const engines = armedEngines(config);
  if (!engines.length) return <span>PAUSED</span>;
  const real = isRealMoney(config);
  return (
    <span
      title={`${real ? 'Armed with REAL money' : 'Armed on paper (imaginary money)'}:\n${engines.map((e) => `• ${e.label}`).join('\n')}`}
      className={cls(
        'min-w-0 truncate font-semibold',
        real ? 'text-krypt-loss' : 'text-krypt-warn',
      )}
    >
      {real ? 'LIVE' : 'PAPER'} · {engines.map((e) => e.short).join(' · ')}
    </span>
  );
}

function NavButton({
  id, label, Icon, active, onClick,
}: {
  id: PageId;
  label: string;
  Icon: React.ComponentType<{ className?: string }>;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      key={id}
      onClick={onClick}
      data-glass-key={id}
      data-tour={navTourId(id)}
      className={cls(
        'group relative z-[1] flex shrink-0 items-center gap-3 rounded-[10px] px-3 py-1.5 text-sm transition-colors duration-200',
        active
          ? 'text-white'
          : 'text-krypt-muted hover:bg-white/[0.04] hover:text-white',
      )}
    >
      <Icon className={cls('h-4 w-4', active && 'text-krypt-purple')} />
      <span>{label}</span>
      {active && <span className="ml-auto h-1.5 w-1.5 rounded-full bg-krypt-purple shadow-[0_0_8px_currentColor]" />}
    </button>
  );
}
