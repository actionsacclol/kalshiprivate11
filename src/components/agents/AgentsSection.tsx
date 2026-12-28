import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Copy, Download, MoreHorizontal, Pause, Pencil, Play, PlugZap, Plus, RotateCcw, Trash2, Upload, X,
} from 'lucide-react';
import type { TraderConfig } from '@shared/types';
import type {
  AgentScore, AutopilotStatus, ForecastScoreboard, McpActivity, McpAgentStatus, McpStatus, McpTradeMode,
} from '@shared/market';
import {
  agentExportJson, agentsOf, DEFAULT_AGENT_ID, effectiveAgentMode, MAX_AGENTS, parseAgentImport,
  type McpAgent,
} from '@shared/agents';
import { ConfirmDialog, Modal } from '../common';
import { GlassButton } from '../glass/GlassButton';
import { GlassSwitch } from '../glass/GlassSwitch';
import { ChoiceCard } from '../SetupSteps';
import { ConnectAgent } from '../ConnectAgent';
import { PasteCard } from '../connect/PasteCard';
import { useAiApps } from '../connect/useAiApps';
import { AgentEditor } from './AgentEditor';
import type { AgentLine } from '../../utils/agentNext';
import { AGENT_TEMPLATES, agentFromTemplate, duplicateAgent, type AgentTemplate } from '../../utils/agentTemplates';
import { upsertAgent } from '../../utils/agentForm';
import { firstMessage } from '../../utils/firstMessage';
import { useToast } from '../../state/ToastProvider';
import { cls, fmtUsd } from '../../utils/format';
import { UNCONFIRMED } from '@shared/errors';
import { errorCode, userMessage } from '../../utils/errors';

/**
 * "Your AIs": the user's own AI traders, one row each: what it is doing, three
 * numbers, and the buttons for the next thing to do with it.
 *
 * Every number is one somebody counted: forecasts from the scoreboard (that
 * agent's own calls only), paper P&L from its own fills. A number nobody
 * produced (nothing loaded, an unmarked position) is a dash or words, never a
 * zero.
 *
 * Nothing here makes an agent live: a new one is always on paper, and saving
 * one keeps the mode it has. That switch is in Go live.
 *
 * Tokens never come here. "Connect" asks main to write that agent's entry into
 * an app; this window only ever learns whether it worked.
 */

/** The server name of the Default agent, in every AI app. */
const DEFAULT_SERVER = 'krypt-trader';

/** The name this agent has inside an AI app. null = not known yet: another
 *  agent's name in the message would make the AI work as that other agent. */
const serverOf = (a: McpAgent, st: McpAgentStatus | null): string | null =>
  st?.serverName ?? (a.id === DEFAULT_AGENT_ID ? DEFAULT_SERVER : null);

/** The mode it really trades in: the backend's answer when it has one (it knows
 *  the account mode, the global mode and the agent's own), else the same rule
 *  here, account mode included. A red LIVE badge on an app in Paper was wrong. */
const modeByConfig = (config: Partial<TraderConfig> | null, a: McpAgent): McpTradeMode =>
  effectiveAgentMode(config?.mcpTradeMode, a, config?.accountMode === 'live' ? 'live' : 'paper');

/** The message offers a practice order only when both agree on paper: the
 *  status is a few seconds old, and right after Go live that order is real. */
const canPractise = (config: Partial<TraderConfig> | null, a: McpAgent, st: McpAgentStatus | null): boolean =>
  modeByConfig(config, a) === 'paper' && (st?.effectiveMode ?? 'paper') === 'paper';

/** Two agents from one template: the second gets a number, or nobody could tell
 *  which one a forecast, an order or an app's entry belongs to. */
function freeName(name: string, agents: McpAgent[]): string {
  const taken = new Set(agents.map((a) => a.name.trim().toLowerCase()));
  let out = name;
  for (let n = 2; taken.has(out.toLowerCase()); n += 1) out = `${name} ${n}`;
  return out;
}

export function AgentsSection({
  config, status, board, activity, patch, autopilot, lineOf, onConnectApp, onRunNow, onPauseAutopilot,
}: {
  config: Partial<TraderConfig> | null;
  status: McpStatus | null;
  board: ForecastScoreboard | null;
  activity: McpActivity | null;
  patch: (p: Record<string, unknown>) => Promise<void>;
  autopilot: AutopilotStatus | null;
  /** What one agent is doing, in a sentence (utils/agentNext.ts). */
  lineOf: (a: McpAgent) => AgentLine;
  onConnectApp: () => void;
  onRunNow: () => void;
  onPauseAutopilot: () => void;
}) {
  const toast = useToast();
  const agents = useMemo(() => agentsOf(config), [config]);
  const [editing, setEditing] = useState<{ agent: McpAgent; isNew: boolean } | null>(null);
  const [picking, setPicking] = useState(false);
  const [connecting, setConnecting] = useState<McpAgent | null>(null);
  const [exporting, setExporting] = useState<McpAgent | null>(null);
  const [importing, setImporting] = useState(false);
  const [deleting, setDeleting] = useState<McpAgent | null>(null);
  // Switching an agent off that still holds paper positions: offer to close
  // them (the confirm only appears when there is something to close).
  const [disabling, setDisabling] = useState<McpAgent | null>(null);
  const [closeToo, setCloseToo] = useState(false);
  const full = agents.length >= MAX_AGENTS;
  const stOf = (id: string): McpAgentStatus | null => status?.agents?.find((x) => x.id === id) ?? null;

  const save = async (list: McpAgent[], extra: Record<string, unknown> = {}): Promise<void> => {
    await patch({ mcpAgents: list, ...extra });
  };

  const onSave = async (a: McpAgent): Promise<void> => {
    // The mode is the one in force, whatever the form was opened with: only Go
    // live makes an agent live, and a new one starts on paper. The form can only
    // take real money away.
    const now = agentsOf(config).find((x) => x.id === a.id)?.mode ?? 'paper';
    const mode = editing?.agent.mode === 'live' && a.mode === 'paper' ? 'paper' : now;
    try {
      await save(upsertAgent(agentsOf(config), { ...a, mode }));
      toast.success(editing?.isNew ? `${a.name} created. Connect it to a client to start.` : `${a.name} saved.`);
      setEditing(null);
    } catch (e) {
      toast.error(userMessage(e));
    }
  };

  /** A template is ready as it is: make the agent, then connect an app to it. */
  const create = async (t: AgentTemplate): Promise<void> => {
    const made = agentFromTemplate(t, agents.map((x) => x.id));
    const a = { ...made, name: freeName(made.name, agents) };
    try {
      await save(upsertAgent(agentsOf(config), a));
      setPicking(false);
      setConnecting(a);
    } catch (e) {
      toast.error(userMessage(e));
    }
  };

  const openPaper = (id: string): number => activity?.paperByAgent?.[id]?.openPositions ?? 0;

  /** Close one agent's paper positions at the bid. Paper only; never live. */
  const closePaper = async (a: McpAgent): Promise<void> => {
    if (!window.krypt.terminal.agentsClosePaper) {
      toast.warn('This version of the app can\'t close an agent\'s paper positions yet.');
      return;
    }
    try {
      const r = await window.krypt.terminal.agentsClosePaper({ agentId: a.id });
      const n = Array.isArray(r?.closed) ? r.closed.length : null;
      const left = Array.isArray(r?.open) ? r.open.length : 0;
      const text = r?.message || (n === null
        ? `${a.name}'s paper positions were closed.`
        : `Closed ${n} paper position${n === 1 ? '' : 's'} of ${a.name}'s at the bid.`);
      // Some could not be sold (no bid): say so rather than "closed".
      if (r?.ok === false || left > 0) toast.push(text, 'warn', 10_000);
      else toast.success(text);
    } catch (e) {
      toast.error(userMessage(e));
    }
  };

  const toggle = async (a: McpAgent, enabled: boolean, close = false): Promise<void> => {
    if (!enabled && close) await closePaper(a);
    try {
      await save(upsertAgent(agentsOf(config), { ...a, enabled, updatedAt: new Date().toISOString() }));
    } catch (e) {
      // Someone who switches an agent off must not walk away from one that is
      // still trading.
      // An unconfirmed one IS saved: "try again" would press the switch back on.
      if (enabled || errorCode(e) === UNCONFIRMED) toast.push(userMessage(e), 'error', 15_000);
      else toast.error(`${a.name} is still on. That did not save. Try again.`);
      return;
    }
    toast.push(enabled ? `${a.name} is on.` : `${a.name} is off: its token is refused until you switch it back on.`, 'info', 5000);
  };

  const askToggle = (a: McpAgent, enabled: boolean): void => {
    if (!enabled && openPaper(a.id) > 0) {
      setCloseToo(false);
      setDisabling(a);
      return;
    }
    void toggle(a, enabled);
  };

  // Deleting the agent Autopilot runs as turns Autopilot OFF. It used to
  // switch Autopilot to Default without a word — Default has its own guide,
  // rules and mode, so the schedule kept spending the user's AI budget as a
  // different trader than the one they set up.
  const remove = async (a: McpAgent, close = false): Promise<void> => {
    if (close) await closePaper(a);
    const runsAutopilot = config?.autopilotAgentId === a.id;
    const extra = runsAutopilot
      ? { autopilotAgentId: DEFAULT_AGENT_ID, autopilotEnabled: false }
      : {};
    try {
      await save(agentsOf(config).filter((x) => x.id !== a.id), extra);
    } catch (e) {
      toast.error(userMessage(e));
      return;
    }
    toast.success(runsAutopilot
      ? `${a.name} deleted, and Autopilot is off (it ran as ${a.name}). Pick an agent and switch it back on when you want.`
      : `${a.name} deleted. Its token no longer works.`);
  };

  const byId = <T extends { agentId: string }>(rows: T[] | undefined, id: string): T | null =>
    rows?.find((r) => r.agentId === id) ?? null;

  return (
    <div className="mb-6">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <h3 className="mr-auto text-sm font-semibold text-white">Your AIs</h3>
        {full && (
          <span className="text-xs text-krypt-dim">That&apos;s the most ({MAX_AGENTS}). Delete one to add another.</span>
        )}
        <GlassButton onClick={onConnectApp} className="px-3 py-1.5 text-xs" data-qa="agent-connect-app">
          <PlugZap className="h-3.5 w-3.5" /> Connect an app
        </GlassButton>
        <GlassButton onClick={() => setPicking(true)} disabled={full} className="px-3 py-1.5 text-xs" data-qa="agent-new">
          <Plus className="h-3.5 w-3.5" /> New agent
        </GlassButton>
      </div>

      <div className="krypt-flat divide-y divide-krypt-border" data-qa="agent-cards">
        {agents.map((a) => (
          <AgentRow
            key={a.id}
            agent={a}
            alone={agents.length === 1}
            eff={stOf(a.id)?.effectiveMode ?? modeByConfig(config, a)}
            line={lineOf(a)}
            message={(() => {
              const server = serverOf(a, stOf(a.id));
              return server === null ? null : firstMessage(canPractise(config, a, stOf(a.id)), server);
            })()}
            score={byId(board?.byAgent, a.id)}
            // Not loaded is unknown; loaded without this agent is no fills.
            paper={activity?.paperByAgent ? activity.paperByAgent[a.id] ?? 'none' : null}
            // Same rule as agentLine: the line and the buttons speak of the same thing.
            autopilot={config?.autopilotEnabled && (config.autopilotAgentId ?? DEFAULT_AGENT_ID) === a.id
              ? { running: !!autopilot?.running, onRunNow, onPause: onPauseAutopilot } : null}
            onToggle={(v) => askToggle(a, v)}
            onConnect={() => setConnecting(a)}
            onEdit={() => setEditing({ agent: a, isNew: false })}
            onDuplicate={() => setEditing({ agent: duplicateAgent(a, agents.map((x) => x.id)), isNew: true })}
            onExport={() => setExporting(a)}
            onDelete={() => { setCloseToo(false); setDeleting(a); }}
            disableDuplicate={full}
          />
        ))}
      </div>

      {picking && (
        <TemplatePicker
          onClose={() => setPicking(false)}
          onCreate={create}
          onBlank={() => {
            setPicking(false);
            setEditing({ agent: agentFromTemplate(null, agents.map((x) => x.id)), isNew: true });
          }}
          onImport={() => { setPicking(false); setImporting(true); }}
        />
      )}
      {editing && (
        <AgentEditor
          agent={editing.agent}
          isNew={editing.isNew}
          config={config}
          otherNames={agents.filter((x) => x.id !== editing.agent.id).map((x) => x.name)}
          onSave={onSave}
          onClose={() => setEditing(null)}
        />
      )}
      {connecting && (
        <ConnectModal
          agent={connecting}
          st={stOf(connecting.id)}
          live={(stOf(connecting.id)?.effectiveMode ?? modeByConfig(config, connecting)) === 'live'}
          canPractise={canPractise(config, connecting, stOf(connecting.id))}
          httpEnabled={!!config?.mcpHttpEnabled}
          onClose={() => setConnecting(null)}
        />
      )}
      {exporting && <ExportModal agent={exporting} onClose={() => setExporting(null)} />}
      {importing && (
        <ImportModal
          taken={agents.map((a) => a.id)}
          onClose={() => setImporting(false)}
          onImport={(a) => { setImporting(false); setEditing({ agent: a, isNew: true }); }}
        />
      )}
      <ConfirmDialog
        open={deleting !== null}
        title={`Delete ${deleting?.name ?? 'this agent'}?`}
        danger
        confirmLabel="Delete"
        onClose={() => setDeleting(null)}
        onConfirm={() => { const a = deleting; setDeleting(null); if (a) void remove(a, closeToo); }}
        body={
          <div className="space-y-2" data-qa="agent-delete-confirm">
            <p>
              Its token stops working immediately: every client you connected as {deleting?.name} is
              refused from now on. Its forecasts, orders and paper fills stay in the records.
            </p>
            {deleting && config?.autopilotAgentId === deleting.id && (
              <p className="text-krypt-warn" data-qa="agent-delete-autopilot">
                Autopilot runs as this agent, so Autopilot will be switched off. Pick another agent
                and switch it back on whenever you like.
              </p>
            )}
            {deleting && openPaper(deleting.id) > 0 ? (
              <ClosePaperChoice n={openPaper(deleting.id)} checked={closeToo} onChange={setCloseToo} />
            ) : (
              <p>Real (Live) positions it opened are never closed by this — close those yourself if you want them gone.</p>
            )}
          </div>
        }
      />
      <ConfirmDialog
        open={disabling !== null}
        title={`Switch ${disabling?.name ?? 'this agent'} off?`}
        confirmLabel="Switch off"
        onClose={() => setDisabling(null)}
        onConfirm={() => { const a = disabling; setDisabling(null); if (a) void toggle(a, false, closeToo); }}
        body={
          <div className="space-y-2">
            <p>Its token is refused until you switch it back on.</p>
            {disabling && (
              <ClosePaperChoice n={openPaper(disabling.id)} checked={closeToo} onChange={setCloseToo} />
            )}
          </div>
        }
      />
    </div>
  );
}

/** "Also close its N paper positions" — offered, never assumed. */
function ClosePaperChoice({ n, checked, onChange }: { n: number; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="flex items-start gap-2 rounded-lg border border-krypt-border bg-krypt-surface2 p-2" data-qa="agent-close-paper">
      <input type="checkbox" className="mt-0.5 h-4 w-4 accent-krypt-accent" checked={checked}
        onChange={(e) => onChange(e.target.checked)} />
      <span>
        Also close its {n} open paper position{n === 1 ? '' : 's'} (sold at the current bid, imaginary
        money). Otherwise they stay open and settle on their own. Real (Live) positions are never
        touched by this.
      </span>
    </label>
  );
}

function AgentRow({
  agent: a, alone, eff, line, message, score, paper, autopilot, onToggle, onConnect, onEdit, onDuplicate,
  onExport, onDelete, disableDuplicate,
}: {
  agent: McpAgent;
  /** The only agent there is. */
  alone: boolean;
  eff: McpTradeMode;
  line: AgentLine;
  /** Its first message, or null while its name inside an app is not known. */
  message: string | null;
  score: AgentScore | null;
  /** null = not loaded; 'none' = loaded, and it has no fills. */
  paper: NonNullable<McpActivity['paperByAgent']>[string] | 'none' | null;
  /** Set when Autopilot is on and runs as this agent. */
  autopilot: { running: boolean; onRunNow: () => void; onPause: () => void } | null;
  onToggle: (v: boolean) => void;
  onConnect: () => void;
  onEdit: () => void;
  onDuplicate: () => void;
  onExport: () => void;
  onDelete: () => void;
  disableDuplicate: boolean;
}) {
  const [more, setMore] = useState(false);
  const pick = (then: () => void) => (): void => { setMore(false); then(); };
  let pnl = '—';
  if (paper === 'none' || paper?.fills === 0) pnl = 'No trades yet';   // no record is not a $0.00 one
  else if (paper && paper.unrealizedUsd !== null) pnl = fmtUsd(paper.realizedUsd + paper.unrealizedUsd, { sign: true });

  return (
    <div className="px-4 py-3" data-qa={`agent-card-${a.id}`}>
      <div className={cls('flex items-center gap-3', !a.enabled && 'opacity-70')}>
        <span className="grid h-9 w-9 shrink-0 place-items-center rounded-lg text-lg" style={{ background: `${a.color}26` }}>
          {a.emoji}
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="truncate text-sm font-semibold text-white" title={a.name}>
              {/* "Default" means nothing to someone with one AI. */}
              {alone && a.id === DEFAULT_AGENT_ID && a.name === 'Default' ? 'Your AI' : a.name}
            </span>
            <ModeBadge eff={eff} configured={a.mode} />
          </div>
          <p
            className={cls('mt-0.5 truncate text-xs', line.tone === 'warn' ? 'text-krypt-warn'
              : line.tone === 'loss' ? 'text-krypt-loss' : line.tone === 'busy' ? 'text-white/80' : 'text-krypt-muted')}
            title={line.title ?? line.text}
            data-qa={`agent-line-${a.id}`}
          >
            {line.text}
          </p>
        </div>
        <div title={a.enabled ? 'On: its token works' : 'Off: its token is refused'}>
          <GlassSwitch checked={a.enabled} onCheckedChange={onToggle} ariaLabel={`${a.name} on/off`} width={38} height={21} />
        </div>
      </div>

      <div className="mt-2 flex flex-wrap items-center gap-x-6 gap-y-2 pl-12">
        {/* No scoreboard row = not loaded (or no forecasts yet): a dash,
            never a counted 0. */}
        <Stat label="Forecasts" value={score ? String(score.total) : '—'} />
        <Stat label="Settled" value={score ? String(score.nPaired) : '—'} />
        <Stat label="Paper P&L" value={pnl} />
        <div className="ml-auto flex flex-wrap items-center gap-1.5">
          {autopilot ? (
            <>
              <button
                type="button" onClick={autopilot.onRunNow} disabled={!a.enabled || autopilot.running}
                className="krypt-btn-default text-xs" data-qa={`agent-run-${a.id}`}
              >
                <Play className="h-3.5 w-3.5" /> Run now
              </button>
              <button type="button" onClick={autopilot.onPause} className="krypt-btn-default text-xs" data-qa={`agent-pause-${a.id}`}>
                <Pause className="h-3.5 w-3.5" /> Pause Autopilot
              </button>
            </>
          ) : (
            <CopyMessage id={a.id} message={message} disabled={!a.enabled} />
          )}
          <button type="button" onClick={onEdit} className="krypt-btn-default text-xs" data-qa={`agent-edit-${a.id}`}>
            <Pencil className="h-3.5 w-3.5" /> Edit
          </button>
          <button
            type="button" onClick={() => setMore(!more)} className="krypt-btn-ghost px-2 text-xs"
            aria-label="More" aria-expanded={more} data-qa={`agent-more-${a.id}`}
          >
            <MoreHorizontal className="h-4 w-4" />
          </button>
        </div>
      </div>

      {more && (
        <div className="mt-2 flex flex-wrap justify-end gap-1">
          <button type="button" onClick={pick(onConnect)} className="krypt-btn-ghost text-xs" disabled={!a.enabled} data-qa={`agent-connect-${a.id}`}>
            <PlugZap className="h-3.5 w-3.5" /> Connect
          </button>
          <button type="button" onClick={pick(onDuplicate)} className="krypt-btn-ghost text-xs" disabled={disableDuplicate} title="Duplicate (as paper)">
            <Copy className="h-3.5 w-3.5" /> Duplicate
          </button>
          <button type="button" onClick={pick(onExport)} className="krypt-btn-ghost text-xs" title="Export (no token, no id)">
            <Download className="h-3.5 w-3.5" /> Export
          </button>
          {a.id !== DEFAULT_AGENT_ID && (
            <button type="button" onClick={pick(onDelete)} className="krypt-btn-ghost text-xs text-krypt-loss" data-qa={`agent-delete-${a.id}`}>
              <Trash2 className="h-3.5 w-3.5" /> Delete
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function CopyMessage({ id, message, disabled }: { id: string; message: string | null; disabled: boolean }) {
  const toast = useToast();
  const [copied, setCopied] = useState(false);
  const timer = useRef(0);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const copy = async (): Promise<void> => {
    if (message === null) return;
    try {
      await navigator.clipboard.writeText(message);
      setCopied(true);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(false), 2_000);
    } catch {
      toast.error('Could not reach the clipboard.');
    }
  };
  return (
    <button
      type="button" onClick={() => void copy()} disabled={disabled || message === null}
      className="krypt-btn-default text-xs" data-qa={`agent-copy-${id}`}
    >
      <Copy className="h-3.5 w-3.5" /> {copied ? 'Copied' : 'Copy the message'}
    </button>
  );
}

function ModeBadge({ eff, configured }: { eff: 'off' | 'paper' | 'live'; configured: 'paper' | 'live' }) {
  if (eff === 'live') {
    return <span className="rounded border border-krypt-loss/50 bg-krypt-loss/15 px-1.5 py-px text-xs font-bold capitalize text-krypt-loss">Live</span>;
  }
  const waiting = configured === 'live';
  return (
    <span
      className="rounded border border-white/10 bg-white/[0.05] px-1.5 py-px text-xs font-bold capitalize text-krypt-muted"
      title={waiting ? 'Set to live; it trades paper until the app is Live and agent trading is Live.' : undefined}
    >
      {eff === 'off' ? 'Read only' : 'Paper'}{waiting ? ' · set live' : ''}
    </span>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-baseline gap-1.5 text-xs">
      <span className="text-krypt-dim">{label}</span>
      <span className="tabular-nums text-white">{value}</span>
    </div>
  );
}

function TemplatePicker({ onCreate, onBlank, onImport, onClose }: {
  onCreate: (t: AgentTemplate) => Promise<void>;
  onBlank: () => void;
  onImport: () => void;
  onClose: () => void;
}) {
  const [sel, setSel] = useState<string>(AGENT_TEMPLATES[0].key);
  const [busy, setBusy] = useState(false);
  const sent = useRef(false);
  const chosen = AGENT_TEMPLATES.find((t) => t.key === sel) ?? null;
  const go = async (): Promise<void> => {
    if (!chosen) { onBlank(); return; }
    if (sent.current) return;                 // a double click made two agents
    sent.current = true;
    setBusy(true);
    try {
      await onCreate(chosen);
    } finally {
      sent.current = false;
      setBusy(false);
    }
  };
  return (
    <Modal open onClose={onClose} maxWidth="max-w-2xl">
      <div className="mb-3 flex items-start gap-3" data-qa="agent-templates">
        <div className="flex-1">
          <h3 className="text-base font-semibold text-white">New agent</h3>
          <p className="text-xs text-krypt-muted">
            Pick a template, or start blank. Every agent starts on paper, and no template is a
            promise of an edge. Results shows how each one does.
          </p>
        </div>
        <button onClick={onClose} className="krypt-btn-ghost p-1" aria-label="Close"><X className="h-4 w-4" /></button>
      </div>
      <div className="grid gap-2 sm:grid-cols-2">
        {AGENT_TEMPLATES.map((t) => (
          <ChoiceCard key={t.key} selected={sel === t.key} onClick={() => setSel(t.key)} testId={`template-${t.key}`}
            title={<span>{t.emoji} {t.title}</span>}>
            {t.blurb}
          </ChoiceCard>
        ))}
        <ChoiceCard selected={sel === 'blank'} onClick={() => setSel('blank')} testId="template-blank" title="✏️ Blank">
          No guide, no rules: the global rails only. Write it yourself.
        </ChoiceCard>
      </div>
      <div className="mt-4 flex items-center justify-end gap-2">
        <button type="button" onClick={onImport} className="mr-auto text-xs text-krypt-muted hover:text-white" data-qa="agent-import">
          Import an agent
        </button>
        <GlassButton onClick={onClose}>Cancel</GlassButton>
        <GlassButton variant="primary" onClick={() => void go()} disabled={busy} data-qa="template-continue">
          {chosen ? 'Create' : 'Continue'}
        </GlassButton>
      </div>
    </Modal>
  );
}

function ConnectModal({ agent, st, live, canPractise: practice, httpEnabled, onClose }: {
  agent: McpAgent; st: McpAgentStatus | null; live: boolean; canPractise: boolean; httpEnabled: boolean; onClose: () => void;
}) {
  const toast = useToast();
  const api = useAiApps(agent.id);
  // The app added last since this opened (or since "Use another AI") gets its
  // next step. Read from the list, so Repair and "Add it again" count too.
  const [since, setSince] = useState(() => Date.now());
  const added = api.busy !== null ? null : (api.apps ?? [])
    .filter((a) => a.entry === 'current' && a.addedAt !== null && a.addedAt >= since)
    .sort((a, b) => (b.addedAt ?? 0) - (a.addedAt ?? 0))[0] ?? null;
  const server = serverOf(agent, st);
  const [rotate, setRotate] = useState(false);
  const copyHttp = async (): Promise<void> => {
    try {
      await window.krypt.terminal.mcpCopyHttpSnippet({ agentId: agent.id });
      toast.success(`HTTP examples for ${agent.name} copied. They contain its token — treat it like a password.`);
    } catch (e) {
      toast.error(userMessage(e));
    }
  };
  return (
    <Modal open onClose={onClose} maxWidth="max-w-2xl">
      <div className="mb-3 flex items-start gap-3" data-qa="agent-connect-modal">
        <span className="grid h-9 w-9 shrink-0 place-items-center rounded-lg text-lg"
          style={{ background: `${agent.color}26`, boxShadow: `inset 0 0 0 1px ${agent.color}66` }}>
          {agent.emoji}
        </span>
        <div className="flex-1">
          <h3 className="text-base font-semibold text-white">Connect {agent.name}</h3>
          <p className="text-xs text-krypt-muted">
            An app you connect here works as {agent.name}: its guide, its rules, its own record.
            {st?.serverName && <> In that app it is called <span className="font-mono text-white">{st.serverName}</span>.</>}
          </p>
        </div>
        <button onClick={onClose} className="krypt-btn-ghost p-1" aria-label="Close"><X className="h-4 w-4" /></button>
      </div>
      {added && server !== null ? (
        <PasteCard
          app={added.id}
          seen={added.seenAt !== null && added.seenAt >= (added.addedAt ?? 0)}
          addedAt={added.addedAt}
          live={live}
          canPractise={practice}
          serverName={server}
          onAddAgain={() => void api.connect([added.id])}
          onUseAnother={() => setSince(Date.now() + 1)}
        />
      ) : <ConnectAgent api={api} agentId={agent.id} />}
      <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-white/[0.06] pt-3 text-xs text-krypt-muted">
        {httpEnabled && (
          <button type="button" className="krypt-btn-default text-xs" onClick={() => void copyHttp()}>
            <Copy className="h-3.5 w-3.5" /> Copy HTTP API examples
          </button>
        )}
        <button type="button" className="krypt-btn-ghost text-xs" onClick={() => setRotate(true)}>
          <RotateCcw className="h-3.5 w-3.5" /> New token for {agent.name}
        </button>
        <span className="ml-auto">To run it in the app instead, pick it under Autopilot → Run as agent.</span>
      </div>
      <ConfirmDialog
        open={rotate}
        title={`New token for ${agent.name}?`}
        confirmLabel="Rotate"
        onClose={() => setRotate(false)}
        onConfirm={() => {
          setRotate(false);
          void window.krypt.terminal.mcpRotateToken({ agentId: agent.id })
            .then(() => { toast.success(`New token. Press Repair on each app connected as ${agent.name}.`); void api.reload(); })
            .catch((e) => toast.error(userMessage(e)));
        }}
        body={<p>Every app connected as {agent.name} is turned away until you press Repair on it and restart it. Your other agents are not affected.</p>}
      />
    </Modal>
  );
}

function ExportModal({ agent, onClose }: { agent: McpAgent; onClose: () => void }) {
  const toast = useToast();
  const text = agentExportJson(agent);
  return (
    <Modal open onClose={onClose} maxWidth="max-w-xl">
      <h3 className="text-base font-semibold text-white">Share {agent.name}</h3>
      <p className="mb-2 text-xs text-krypt-muted">
        Its name, look, guide and rules. No token, no id, no records, and no mode: whoever imports it
        starts on paper.
      </p>
      <textarea readOnly value={text} rows={12} className="krypt-input font-mono text-xs" data-qa="agent-export-json" />
      <div className="mt-3 flex justify-end gap-2">
        <GlassButton onClick={onClose}>Close</GlassButton>
        <GlassButton
          variant="primary"
          onClick={() => {
            void navigator.clipboard.writeText(text)
              .then(() => toast.success('Copied. Paste it anywhere, or into Import on another machine.'))
              .catch(() => toast.error('Could not reach the clipboard.'));
          }}
        >
          <Copy className="h-4 w-4" /> Copy
        </GlassButton>
      </div>
    </Modal>
  );
}

function ImportModal({ taken, onImport, onClose }: {
  taken: string[]; onImport: (a: McpAgent) => void; onClose: () => void;
}) {
  const [text, setText] = useState('');
  const [error, setError] = useState<string | null>(null);
  return (
    <Modal open onClose={onClose} maxWidth="max-w-xl">
      <h3 className="text-base font-semibold text-white">Import an agent</h3>
      <p className="mb-2 text-xs text-krypt-muted">
        Paste a shared agent. It arrives as a new agent on paper, and you review it in the editor
        before anything is saved. Nothing in the file can switch it to live.
      </p>
      <textarea
        value={text} rows={10} onChange={(e) => { setText(e.target.value); setError(null); }}
        className="krypt-input font-mono text-xs" placeholder='{"kryptTraderAgent": 1, "agent": { … }}'
        data-qa="agent-import-json"
      />
      {error && <p className="mt-1 text-xs text-krypt-loss">{error}</p>}
      <div className="mt-3 flex justify-end gap-2">
        <GlassButton onClick={onClose}>Cancel</GlassButton>
        <GlassButton
          variant="primary"
          disabled={!text.trim()}
          onClick={() => {
            const r = parseAgentImport(text, taken);
            if (r.ok) onImport(r.agent); else setError(r.error);
          }}
        >
          <Upload className="h-4 w-4" /> Review
        </GlassButton>
      </div>
    </Modal>
  );
}
