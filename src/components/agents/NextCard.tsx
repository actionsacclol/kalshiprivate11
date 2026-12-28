import { useState } from 'react';
import type { ReactNode } from 'react';
import type { AutopilotStatus } from '@shared/market';
import type { TraderConfig } from '@shared/types';
import { aiAppName, type AiAppId } from '@shared/aiApps';
import { agentsOf, DEFAULT_AGENT_ID } from '@shared/agents';
import { ConnectAgent } from '../ConnectAgent';
import { AutopilotQuickstart } from '../AutopilotQuickstart';
import { PasteCard } from '../connect/PasteCard';
import type { AiAppsApi } from '../connect/useAiApps';
import { GlassButton } from '../glass/GlassButton';
import { useToast } from '../../state/ToastProvider';
import { upsertAgent } from '../../utils/agentForm';
import { PROVIDERS } from '../../utils/autopilotQuickstart';
import { chance, type AgentLine, type NextStep } from '../../utils/agentNext';
import { userMessage } from '../../utils/errors';

/**
 * The one card that says what to do now: set up, fix, or nothing at all. Which
 * step it is comes from data (utils/agentNext.ts). At most ONE bright button is
 * on the page, and it is in here.
 */

/** Something the user opened themselves, shown in place of the step. */
export type NextView = null | { kind: 'pick' } | { kind: 'setup'; startAt?: 'key' } | { kind: 'paste'; app: AiAppId };
export type PanelId = 'results' | 'limits' | 'autopilot' | 'connection';

export function NextCard({
  step, view, setView, api, config, autopilot, line, canPractise, serverName, patch, onOpen, onRunNow,
}: {
  step: NextStep;
  view: NextView;
  setView: (v: NextView) => void;
  api: AiAppsApi;
  config: Partial<TraderConfig> | null;
  autopilot: AutopilotStatus | null;
  /** What the AI is doing right now; null when it is not doing anything. */
  line: AgentLine | null;
  canPractise: boolean;
  serverName?: string;
  patch: (p: Partial<TraderConfig>) => Promise<void>;
  onOpen: (p: PanelId) => void;
  onRunNow: () => Promise<void>;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const run = (what: () => Promise<unknown>) => async (): Promise<void> => {
    setBusy(true);
    try { await what(); } catch (e) { toast.error(userMessage(e)); } finally { setBusy(false); }
  };
  const close = (): void => setView(null);

  const pick = (closable: boolean): ReactNode => (
    <>
      <ConnectAgent
        api={api} onAutopilot={() => setView({ kind: 'setup' })}
        onConnected={(ids) => setView({ kind: 'paste', app: ids[0] })}
      />
      {closable && <Quiet onClick={close}>Close</Quiet>}
    </>
  );
  const paste = (app: AiAppId, closable: boolean): ReactNode => {
    const a = api.apps?.find((x) => x.id === app);
    return (
      <>
        <PasteCard
          app={app} addedAt={a?.addedAt ?? null} live={api.live} canPractise={canPractise} serverName={serverName} line={line}
          seen={!!a && a.seenAt !== null && a.seenAt >= (a.addedAt ?? 0)}
          onAddAgain={() => void api.connect([app])} onUseAnother={() => setView({ kind: 'pick' })}
        />
        {closable && <Quiet onClick={close}>Close</Quiet>}
      </>
    );
  };

  // A stopped engine comes before anything the user opened: none of it would work.
  const down = step.kind === 'engineDown' || step.kind === 'loading';
  if (view && !down) {
    const setup = step.kind === 'pick' || step.kind === 'paste';
    return (
      <Shell id={`view-${view.kind}`}>
        {view.kind === 'setup' && (
          <AutopilotQuickstart startAt={view.startAt} onDone={close} onBack={() => setView(step.kind === 'pick' ? null : { kind: 'pick' })} />
        )}
        {view.kind === 'pick' && pick(step.kind !== 'pick')}
        {view.kind === 'paste' && paste(view.app, !setup)}
      </Shell>
    );
  }

  switch (step.kind) {
    case 'none':
      return null;
    case 'loading':
      return <Shell id="loading"><p className="text-sm text-krypt-dim">Checking...</p></Shell>;
    case 'pick':
      return <Shell id="pick">{pick(false)}</Shell>;
    case 'paste':
      return <Shell id="paste">{paste(step.app, false)}</Shell>;
    case 'engineDown':
      return <Say id="engineDown" title="Krypt Trader's engine is not running" text="Press Restart at the top." />;
    case 'serverOff':
      return (
        <Say id="serverOff" title="Your AI cannot reach Krypt Trader" text="The connection is switched off.">
          <Bright busy={busy} onClick={run(api.turnOn)}>Turn it on</Bright>
        </Say>
      );
    case 'portTaken':
      return (
        <Say id="portTaken" title="Your AI cannot reach Krypt Trader" text="Another program is in the way.">
          <Bright busy={api.fixing} onClick={run(api.fixPort)}>{api.fixing ? 'Fixing...' : 'Fix it'}</Bright>
        </Say>
      );
    case 'tradingOff':
      return (
        <Say id="tradingOff" title="Your AI cannot trade" text="It can still read markets and make forecasts.">
          <Bright busy={busy} onClick={run(() => patch({ mcpTradeMode: 'paper' }))}>Allow practice trades</Bright>
        </Say>
      );
    case 'repair': {
      const old = (api.apps ?? []).filter((a) => a.entry === 'stale').map((a) => a.id);
      const names = (old.length ? old : [step.app]).map(aiAppName).join(', ');
      return (
        <Say id="repair" title={`${names}: repair needed`} text="The connection is out of date.">
          <Bright
            busy={busy || api.busy !== null}
            onClick={run(async () => {
              if ((await api.connect(old.length ? old : [step.app])).length) toast.success(`Repaired. Now restart ${names}.`);
            })}
          >
            Repair
          </Bright>
        </Say>
      );
    }
    case 'autopilotStuck': {
      const provider = PROVIDERS.find((p) => p.id === autopilot?.provider)?.name ?? 'your AI';
      const agent = agentsOf(config).find((a) => a.id === (config?.autopilotAgentId ?? DEFAULT_AGENT_ID));
      switch (step.why) {
        case 'agentGone':
          return (
            <Say id="agentGone" title="Autopilot has no agent" text="Its agent was deleted. Pick another one.">
              <Bright busy={busy} onClick={() => onOpen('autopilot')}>Open Autopilot</Bright>
            </Say>
          );
        case 'agentOff':
          return (
            <Say id="agentOff" title="Autopilot is waiting" text="Its agent is switched off.">
              <Bright
                busy={busy}
                onClick={run(async () => {
                  if (!agent) return;
                  if (api.live && agent.mode === 'live' && !window.confirm(`${agent.name} is set to Live. When it is on, it can place REAL-money orders. Switch it on?`)) return;
                  await patch({ mcpAgents: upsertAgent(agentsOf(config), { ...agent, enabled: true }) });
                })}
              >
                Switch it on
              </Bright>
            </Say>
          );
        case 'noKey':
          return (
            <Say id="noKey" title="Autopilot needs a key" text={`No working key is saved for ${provider}.`}>
              <Bright busy={busy} onClick={() => setView({ kind: 'setup', startAt: 'key' })}>Add a key</Bright>
            </Say>
          );
        case 'budget':
          return (
            <Say id="budget" title="Autopilot is done for today" text="It reached the daily limit you set. It goes on tomorrow.">
              <button type="button" className="krypt-btn-default" onClick={() => onOpen('autopilot')}>Change the limit</button>
            </Say>
          );
        default:
          return (
            <Say id="failed" title="The last run did not work" text={step.detail ?? ''}>
              <button type="button" className="krypt-btn-ghost" onClick={() => setView({ kind: 'setup', startAt: 'key' })}>Change the AI or its key</button>
              <Bright busy={busy} onClick={run(onRunNow)}>Try again</Bright>
            </Say>
          );
      }
    }
    case 'firstRun':
      return <Say id="firstRun" title="Your AI is working" text={line?.text ?? 'Starting. This takes a minute or two.'} />;
    case 'firstForecast': {
      const { row } = step;
      const fair = chance(row.fairValueCents);
      const mid = chance(row.marketMidCents);
      return (
        <Say id="firstForecast" title="First forecast saved" text={row.title ?? row.ticker}>
          <button type="button" className="krypt-btn-default" onClick={() => onOpen('results')}>See results</button>
          <div className="order-first w-full text-sm text-white/90">
            <p>{mid ? `Your AI says ${fair} yes. The market says ${mid}.` : `Your AI says ${fair} yes. The market had no clear price.`}</p>
            <p className="mt-1 text-krypt-muted">When this market ends, you will see who was closer.</p>
          </div>
        </Say>
      );
    }
    default:
      return null;
  }
}

function Shell({ id, children }: { id: string; children: ReactNode }) {
  return <div className="krypt-card mb-6 max-w-2xl" data-testid={`next-${id}`}>{children}</div>;
}

function Say({ id, title, text, children }: { id: string; title: string; text: string; children?: ReactNode }) {
  return (
    <Shell id={id}>
      <h3 className="text-base font-semibold text-white">{title}</h3>
      {text && <p className="mt-1 text-sm text-krypt-muted">{text}</p>}
      {children && <div className="mt-4 flex flex-wrap items-center gap-2">{children}</div>}
    </Shell>
  );
}

function Bright({ busy, onClick, children }: { busy: boolean; onClick: () => void; children: ReactNode }) {
  return <GlassButton variant="primary" disabled={busy} onClick={onClick}>{children}</GlassButton>;
}

function Quiet({ onClick, children }: { onClick: () => void; children: ReactNode }) {
  return <button type="button" className="mt-4 block text-xs text-krypt-muted hover:text-white" onClick={onClick}>{children}</button>;
}
