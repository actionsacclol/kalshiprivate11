import { useEffect, useMemo, useRef, useState } from 'react';
import { ShieldCheck } from 'lucide-react';
import type {
  AutopilotStatus, ForecastScoreboard, McpActivity, McpStatus, McpToolCallEvent,
} from '@shared/market';
import type { TraderConfig } from '@shared/types';
import type { PageId } from '../App';
import { agentsOf, DEFAULT_AGENT_ID, effectiveAgentMode, type McpAgent } from '@shared/agents';
import { Page } from '../components/common';
import { AutopilotPanel } from '../components/AutopilotPanel';
import { GoLivePanel } from '../components/GoLivePanel';
import { GuideVideoButton } from '../components/GuideVideo';
import { AgentsSection } from '../components/agents/AgentsSection';
import { Approvals } from '../components/agents/Approvals';
import { ConnectionPanel } from '../components/agents/ConnectionPanel';
import { LimitsPanel } from '../components/agents/LimitsPanel';
import { LiveBar } from '../components/agents/LiveBar';
import { NextCard, type NextView, type PanelId } from '../components/agents/NextCard';
import { PaperAndOrders, Scoreboard } from '../components/agents/Results';
import { useAiApps } from '../components/connect/useAiApps';
import { useApp } from '../state/AppStateProvider';
import { usePoll } from '../state/TerminalProvider';
import { useToast } from '../state/ToastProvider';
import { agentForecasts, agentLine, hasWorked, LIVE_CALL_MS, nextStep } from '../utils/agentNext';
import { agentsLiveOnProduction, backToPaperPatch } from '../utils/goLive';
import { UNCONFIRMED } from '@shared/errors';
import { errorCode, userMessage } from '../utils/errors';
import { cls } from '../utils/format';

/**
 * AI Agents: connect an AI, give it a job, see what it does.
 *
 * Top to bottom: is real money on, is an order waiting, the ONE thing to do
 * next, the AIs. Everything else is in four closed panels. The page has no
 * steps of its own to remember: what it shows is worked out from data in
 * utils/agentNext.ts, so it can never call a broken connection "done".
 */
const PANELS: { id: PanelId; label: string }[] = [
  { id: 'results', label: 'Results' },
  { id: 'limits', label: 'Trading and limits' },
  { id: 'autopilot', label: 'Autopilot' },
  { id: 'connection', label: 'Connection' },
];

/** Each agent's newest call since the page opened. */
function useNewestCalls(): Record<string, McpToolCallEvent> {
  const [calls, setCalls] = useState<Record<string, McpToolCallEvent>>({});
  useEffect(() => window.krypt.terminal.onMcpToolCall?.((d) => {
    if (d?.kind === 'call') setCalls((c) => ({ ...c, [d.agentId ?? DEFAULT_AGENT_ID]: d }));
  }), []);
  return calls;
}

export function AiAgentsPage({ onNav }: { onNav?: (p: PageId) => void } = {}) {
  const { config, refresh, backend } = useApp();
  const toast = useToast();
  const [open, setOpen] = useState<PanelId | null>(null);
  const [view, setView] = useState<NextView>(null);
  const [goLiveOpen, setGoLiveOpen] = useState(false);
  const api = useAiApps();
  const calls = useNewestCalls();

  // Keyed on the account mode: a Paper ↔ Live switch is a different book, so
  // the previous one's orders, spend and paper P&L are dropped and the new
  // book is read at once rather than shown under the new label for a poll.
  const acctMode = config?.accountMode ?? 'paper';
  const status = usePoll<McpStatus>(() => window.krypt.terminal.mcpStatus(), 5_000, [acctMode]);
  const activity = usePoll<McpActivity>(
    () => window.krypt.terminal.mcpActivity({ limit: 100 }), 10_000, [acctMode]);
  const board = usePoll<ForecastScoreboard>(
    () => window.krypt.terminal.aiScoreboard(), 30_000, [acctMode]);
  const autopilot = usePoll<AutopilotStatus>(() => window.krypt.terminal.autopilotStatus(), 5_000, []);

  useEffect(() => window.krypt.terminal.onMcpOrder(() => {
    activity.reload();
    status.reload();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }), []);

  // A saved forecast is what the setup waits for, and the scoreboard is read
  // every 30 s: read it now, so "First forecast saved" is there when it is.
  const lastSave = Object.values(calls)
    .filter((c) => c.outcome === 'ok' && c.tool?.startsWith('record_forecast'))
    .reduce((t, c) => Math.max(t, c.at), 0);
  useEffect(() => {
    if (lastSave) board.reload();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastSave]);

  // Set when a change was saved but the engine did not confirm it while agents
  // were live: the config then says paper, and the red bar must not go with it.
  const [unsure, setUnsure] = useState(false);
  useEffect(() => {
    if (status.data && !status.data.agents?.some((a) => a.effectiveMode === 'live')) setUnsure(false);
  }, [status.data]);
  const patch = async (p: Partial<TraderConfig>): Promise<void> => {
    try {
      await window.krypt.config.update(p);
    } catch (e) {
      if (errorCode(e) === UNCONFIRMED && agentsLiveOnProduction(config)) setUnsure(true);
      await refresh.state().catch(() => {});
      throw e;
    }
    await refresh.state();
    status.reload();
    autopilot.reload();
  };
  /** For switches and buttons with no error place of their own. */
  const save = async (p: Partial<TraderConfig>): Promise<void> => {
    try { await patch(p); } catch (e) { toast.error(userMessage(e)); }
  };
  const runNow = async (): Promise<void> => {
    try {
      const r = await window.krypt.terminal.autopilotRunNow();
      if (!r.ok) toast.warn(r.message);
    } catch (e) {
      toast.error(userMessage(e));
    }
    autopilot.reload();
  };

  const s = status.data;
  // The book the app trades in now: 'paper' or 'production' (Live).
  const env = s?.env ?? (acctMode === 'live' ? 'production' : 'paper');
  const live = agentsLiveOnProduction(config);
  const data = { config, status: s, board: board.data, activity: activity.data, autopilot: autopilot.data };
  const step = nextStep({
    ...data, apps: api.apps, engineUp: backend?.status === 'running' || backend?.status === 'starting',
  });

  const titles = useMemo(
    () => new Map((board.data?.recent ?? []).map((r) => [r.ticker, r.title])), [board.data]);
  const lineOf = (agent: McpAgent) => agentLine({
    agent, config, status: s, autopilot: autopilot.data, call: calls[agent.id] ?? null,
    titleOf: (t) => titles.get(t) ?? null, now: Date.now(),
  });
  const agents = agentsOf(config);
  const main = agents.find((a) => a.id === DEFAULT_AGENT_ID) ?? agents[0];
  const runner = agents.find((a) => a.id === (config?.autopilotAgentId ?? DEFAULT_AGENT_ID)) ?? main;
  const doer = step.kind === 'firstRun' ? runner : main;
  const busyNow = (!!calls[doer.id] && Date.now() - calls[doer.id].at < LIVE_CALL_MS)
    || (step.kind === 'firstRun' && !!autopilot.data?.running);

  // Not while the first app is still silent: the card above has its one job then.
  const started = !!api.apps?.some((a) => a.seenAt !== null) || hasWorked(data) || !!config?.autopilotEnabled || agents.length > 1
    // Its switch is in the list, and nothing can connect until it is on.
    || !main.enabled;
  // A panel opens at the bottom of the page and the card at the top: without
  // this a press can seem to do nothing.
  const panelsRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  useEffect(() => { if (open) panelsRef.current?.scrollIntoView?.({ block: 'start' }); }, [open]);
  useEffect(() => { if (view) cardRef.current?.scrollIntoView?.({ block: 'nearest' }); }, [view]);
  const show = (p: PanelId): void => setOpen((cur) => (cur === p ? null : p));

  return (
    <Page
      title="AI Agents"
      subtitle={live ? undefined : 'Let an AI study Kalshi markets and trade with practice money.'}
      actions={(
        <>
          <GuideVideoButton />
          {(live || agentForecasts(board.data) > 0) && (
            <button type="button" onClick={() => setGoLiveOpen(true)} className="krypt-btn-default" data-qa="golive-open">
              <ShieldCheck className="h-4 w-4" /> {live ? 'Live setup' : 'Go live'}
            </button>
          )}
        </>
      )}
    >
      {unsure && !live && (
        <div className="mb-4 rounded-lg border border-krypt-loss/60 bg-krypt-loss/15 px-4 py-3" role="alert" data-qa="live-unsure">
          <div className="text-sm font-semibold text-white">Agents may still be LIVE</div>
          <div className="text-xs text-white/70">The engine did not confirm the change. Press Restart at the top.</div>
        </div>
      )}
      {live && <LiveBar config={config} onBackToPaper={() => patch(backToPaperPatch())} />}
      {s && s.pending.length > 0 && (
        <Approvals pending={s.pending} env={env} onDone={() => { status.reload(); activity.reload(); }} />
      )}

      <div ref={cardRef}>
      <NextCard
        step={step} view={view} setView={setView} api={api} config={config} autopilot={autopilot.data}
        line={busyNow ? lineOf(doer) : null} serverName={s?.agents?.find((a) => a.id === main.id)?.serverName}
        canPractise={effectiveAgentMode(config?.mcpTradeMode, main, acctMode === 'live' ? 'live' : 'paper') === 'paper'
          && (s?.agents?.find((a) => a.id === main.id)?.effectiveMode ?? 'paper') === 'paper'}
        patch={patch} onOpen={setOpen} onRunNow={runNow}
      />
      </div>

      {started && (
        <AgentsSection
          config={config} status={s} board={board.data} activity={activity.data} patch={patch}
          autopilot={autopilot.data} lineOf={lineOf} onConnectApp={() => setView({ kind: 'pick' })}
          onRunNow={() => void runNow()} onPauseAutopilot={() => void save({ autopilotEnabled: false })}
        />
      )}

      <div ref={panelsRef} className="mb-5 flex flex-wrap items-center gap-1 border-t border-krypt-border pt-4" data-qa="agent-panels">
        <span className="mr-2 text-xs text-krypt-dim">More</span>
        {PANELS.map((p) => (
          <button
            key={p.id} type="button" aria-expanded={open === p.id} onClick={() => show(p.id)}
            className={cls('text-xs', open === p.id ? 'krypt-btn-default' : 'krypt-btn-ghost')} data-qa={`panel-${p.id}`}
          >
            {p.label}
          </button>
        ))}
      </div>
      {open === 'results' && (
        <>
          <Scoreboard board={board.data} error={board.error} />
          <PaperAndOrders
            data={activity.data} error={activity.error} onReset={() => onNav?.('settings')}
            names={Object.fromEntries(agents.map((a) => [a.id, a.name]))}
          />
        </>
      )}
      {open === 'limits' && (
        <LimitsPanel config={config} status={s} env={env} patch={save} onGoLive={() => setGoLiveOpen(true)} />
      )}
      {open === 'autopilot' && <AutopilotPanel />}
      {open === 'connection' && (
        <ConnectionPanel
          config={config} status={s} error={status.error} api={api} patch={save} onNav={onNav} onChanged={status.reload}
        />
      )}

      {goLiveOpen && (
        <GoLivePanel
          board={board.data} paper={activity.data?.paper ?? null} paperByAgent={activity.data?.paperByAgent ?? null}
          onClose={() => setGoLiveOpen(false)} onNav={onNav}
        />
      )}
    </Page>
  );
}
