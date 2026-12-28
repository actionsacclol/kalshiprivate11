import { useEffect, useRef } from 'react';
import { GlassBackdrop } from './components/glass/GlassBackdrop';
import { TitleBar } from './components/TitleBar';
import { Sidebar } from './components/Sidebar';
import { TopBar } from './components/TopBar';
import { SectionTabs } from './components/SectionTabs';
import { Crypto15mLiveBanner } from './components/Crypto15mLiveBanner';
import { AppStateProvider, useApp } from './state/AppStateProvider';
import { ToastProvider, useToast } from './state/ToastProvider';
import { GuideHost } from './components/tour/GuideHost';
import { KalshiAccountGate } from './components/KalshiSignup';
import { autoOnboarding } from '@shared/onboarding';
import { DashboardPage } from './pages/Dashboard';
import { StrategiesPage } from './pages/Strategies';
import { SettingsPage } from './pages/Settings';
import { PositionsPage } from './pages/Positions';
import { SignalsPage } from './pages/Signals';
import { HistoryPage } from './pages/History';
import { ApiKeysPage } from './pages/ApiKeys';
import { GuidePage } from './pages/Guide';
import { VisualizerPage } from './pages/Visualizer';
import { Crypto15mPage } from './pages/Crypto15m';
import { PerpsPage } from './pages/Perps';
import { BacktestPage } from './pages/Backtest';
import { BrainPage } from './pages/Brain';
import { ScriptsPage } from './pages/Scripts';
import { TerminalPage } from './pages/Terminal';
import { TerminalPortfolioPage } from './pages/TerminalPortfolio';
import { PrivacyPage } from './pages/Privacy';
import { RemotePage } from './pages/Remote';
import { AiAgentsPage } from './pages/AiAgents';
import { TerminalProvider } from './state/TerminalProvider';
import { agentCallEvent, agentEvent, publishActivity, ruleEvent } from './state/activity';

import { PageGuard, usePersistedPage } from './components/PageGuard';
import { useWindowVisibility } from './state/visibility';
import type { PageId } from './state/lastPage';

// Where the app opens (the last page, else AI Agents, the front door) lives in
// state/lastPage.ts, next to the rule that a crashed page is never reopened.
export type { PageId } from './state/lastPage';

export default function App() {
  return (
    <ToastProvider>
      <AppStateProvider>
        <TerminalProvider>
          <Shell />
        </TerminalProvider>
      </AppStateProvider>
    </ToastProvider>
  );
}

/** Real agent orders are heard of on every page. One that waits for the user's
 *  OK expires after 10 minutes; AI Agents shows the order itself. */
export function useReviewToast(page: PageId, setPage: (p: PageId) => void): void {
  const toast = useToast();
  // Read when the event comes: subscribing again on every page change could
  // miss an order in between.
  const pageRef = useRef(page);
  useEffect(() => { pageRef.current = page; }, [page]);
  const told = useRef(new Set<number>());
  useEffect(() => window.krypt.terminal.onMcpOrder((d) => {
    // The backend adds the id only to an order it queued, never to a sent one.
    const id = d.approvalId;
    // A real order that was sent, or a setting an agent changed: the dialog that
    // turns approvals off promises "You will still be told about every order".
    if (typeof id !== 'number') {
      if (d.mode === 'live' || d.mode === 'action') toast.push(d.message, 'info', 10_000);
      return;
    }
    if (d.mode !== 'live' || told.current.has(id)) return;
    told.current.add(id);
    if (pageRef.current === 'aiAgents') return;
    toast.push('Your AI wants to place a real order.', 'warn', 60_000, {
      label: 'Review', onClick: () => setPage('aiAgents'),
    });
  }), [setPage, toast]);
}

function Shell() {
  const [page, setPage, onPageCrash] = usePersistedPage();
  // Minimized or in the tray: pause every animation and the Agent
  // Hub's render loop. See state/visibility.ts.
  useWindowVisibility();
  const { state } = useApp();
  const toast = useToast();
  useReviewToast(page, setPage);

  // A standing instruction firing is a money moment and can happen while the
  // user is on any page — so it surfaces app-wide, not only on the Terminal.
  // Desktop notification, not a webhook: it stays on this machine.
  useEffect(() => window.krypt.terminal.onRule((d) => {
    const { message } = d;
    publishActivity(() => ruleEvent(d));
    toast.push(message, 'warn', 12_000);
    try {
      // eslint-disable-next-line no-new
      new Notification('Krypt Terminal', { body: message, silent: true });
    } catch { /* headless / permission denied — never break the toast */ }
  }), [toast]);

  // The tray's "Resume Live Trading…" opens the app here instead of arming
  // real money unasked (electron/system/tray-logic.ts): land on the
  // Dashboard and point at the button that asks first.
  useEffect(() => window.krypt.app.onNavigate?.((p) => {
    if (p !== 'dashboard') return;
    setPage('dashboard');
    toast.push('To resume LIVE trading, press Start Trading at the top right. It asks before using real money.', 'info', 10_000);
  }), [setPage, toast]);

  // Backend pushes that already reach this window, mirrored onto the activity
  // bus (renderer memory only) so the Agent Hub can replay the last few
  // minutes when it opens. Listening adds no backend work: these events are
  // sent whether or not anyone subscribes.
  useEffect(() => {
    const offAgent = window.krypt.terminal.onMcpOrder((d) => publishActivity(() => agentEvent(d)));
    // Every tool call the user's own agents make (throttled and whitelisted
    // backend-side). Optional-chained: an older preload has no such channel.
    const offCalls = window.krypt.terminal.onMcpToolCall?.((d) => publishActivity(() => agentCallEvent(d)));
    const offScript = window.krypt.scripts.onStatus((d) => publishActivity(() => (
      d.enabled ? null : {
        kind: 'script', op: 'autoDisabled', name: null, id: d.id, ok: false, errors: null,
        detail: d.lastError ?? null,
      })));
    return () => { offAgent(); offCalls?.(); offScript(); };
  }, []);

  // Onboarding (first run, after an update, and replay), the app tour and its
  // one-time offer all live in GuideHost; see there for why the modal is not
  // keyed straight off acceptedDisclaimer.
  const auto = autoOnboarding(state);

  return (
    <GuideHost needsOnboarding={auto === 'first'} needsUpdateOnboarding={auto === 'update'} page={page} setPage={setPage}>
    <div className="flex h-full w-full flex-col">
      {/* Fixed z-0 and FIRST, so the positioned-but-z-auto row below paints
          over it without becoming a stacking context — page modals at z-50
          must still outrank the title bar's z-30. */}
      <GlassBackdrop />
      <TitleBar />
      <div className="relative flex h-[calc(100%-2.25rem)] w-full">
        <Sidebar page={page} setPage={setPage} />
        <main className="relative flex flex-1 flex-col overflow-hidden">
          <TopBar page={page} />
          <Crypto15mLiveBanner />
          <SectionTabs page={page} setPage={setPage} />
          {/* Only the page is guarded: the TopBar's Pause and the 15m kill
              banner above must survive any page crashing. */}
          <div className="flex-1 overflow-hidden">
            <PageGuard page={page} setPage={setPage} onCrash={onPageCrash}>
              <PageRouter page={page} setPage={setPage} />
            </PageGuard>
          </div>
        </main>
      </div>
    </div>
    <KalshiAccountGate />
    </GuideHost>
  );
}

function PageRouter({ page, setPage }: { page: PageId; setPage: (p: PageId) => void }) {
  switch (page) {
    case 'dashboard': return <DashboardPage onNav={setPage} />;
    case 'strategies': return <StrategiesPage onNav={setPage} />;
    case 'positions': return <PositionsPage />;
    case 'signals': return <SignalsPage />;
    case 'history': return <HistoryPage />;
    case 'settings': return <SettingsPage />;
    case 'api': return <ApiKeysPage />;
    case 'guide': return <GuidePage />;
    case 'visualizer': return <VisualizerPage />;
    case 'crypto15m': return <Crypto15mPage />;
    case 'perps': return <PerpsPage />;
    case 'backtest': return <BacktestPage />;
    case 'brain': return <BrainPage onNav={setPage} />;
    case 'scripts': return <ScriptsPage />;
    case 'terminal': return <TerminalPage onNav={setPage} />;
    case 'terminalPortfolio': return <TerminalPortfolioPage />;
    case 'privacy': return <PrivacyPage />;
    case 'remote': return <RemotePage />;
    case 'aiAgents': return <AiAgentsPage onNav={setPage} />;
    default: return <AiAgentsPage onNav={setPage} />;
  }
}
