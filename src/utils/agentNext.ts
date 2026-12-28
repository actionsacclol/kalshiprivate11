import type { TraderConfig } from '@shared/types';
import type {
  AutopilotStatus, ForecastRow, ForecastScoreboard, McpActivity, McpStatus, McpToolCallEvent,
} from '@shared/market';
import type { AiAppId, AiAppState } from '@shared/aiApps';
import { agentsOf, DEFAULT_AGENT_ID, type McpAgent } from '@shared/agents';
import { fmtRelative, fmtTimeShort } from './format';

/**
 * The AI Agents page, decided from data: the ONE thing to do next, and one line
 * per AI about what it is doing. Nothing is saved, so the page can never say
 * "done" while the connection is broken, and an old user never sees the setup.
 */

type Cfg = Partial<TraderConfig> | null | undefined;

export type NextStep =
  | { kind: 'loading' }
  | { kind: 'engineDown' }
  | { kind: 'serverOff' }
  | { kind: 'portTaken' }
  | { kind: 'tradingOff' }
  | { kind: 'repair'; app: AiAppId }
  | { kind: 'autopilotStuck'; why: 'agentGone' | 'agentOff' | 'noKey' | 'budget' | 'failed'; detail: string | null }
  | { kind: 'pick' }
  | { kind: 'paste'; app: AiAppId; seen: boolean }
  /** Autopilot is on and has saved nothing yet. */
  | { kind: 'firstRun' }
  | { kind: 'firstForecast'; row: ForecastRow }
  | { kind: 'none' };

export interface NextInput {
  engineUp: boolean;
  config: Cfg;
  status: McpStatus | null;
  apps: AiAppState[] | null;
  board: ForecastScoreboard | null;
  activity: McpActivity | null;
  autopilot: AutopilotStatus | null;
}

export const isConnected = (apps: AiAppState[] | null): boolean =>
  !!apps?.some((a) => a.entry !== 'none' || a.seenAt !== null);

/** Forecasts agents made (the Analyse button's own are not theirs). */
export const agentForecasts = (board: ForecastScoreboard | null): number =>
  (board?.byAgent ?? []).reduce((n, a) => n + a.total, 0);

export function hasWorked(i: Pick<NextInput, 'board' | 'activity' | 'autopilot'>): boolean {
  return agentForecasts(i.board) > 0 || !!i.activity?.orders.length
    || (i.autopilot?.today.runs ?? 0) > 0 || !!i.autopilot?.runs.length;
}

/** The app the first message is for: the one just added, else the last one seen. */
function pasteApp(apps: AiAppState[]): AiAppState | null {
  const newest = (by: 'addedAt' | 'seenAt'): AiAppState | null => apps
    .filter((a) => a.entry === 'current' && a[by] !== null)
    .sort((a, b) => (b[by] ?? 0) - (a[by] ?? 0))[0] ?? null;
  return newest('addedAt') ?? newest('seenAt') ?? apps.find((a) => a.entry !== 'none' || a.seenAt !== null) ?? null;
}

function stuck(config: Cfg, ap: AutopilotStatus): Extract<NextStep, { kind: 'autopilotStuck' }> | null {
  const id = config?.autopilotAgentId ?? DEFAULT_AGENT_ID;
  const agent = agentsOf(config).find((a) => a.id === id);
  const make = (why: 'agentGone' | 'agentOff' | 'noKey' | 'budget' | 'failed', detail: string | null = null) =>
    ({ kind: 'autopilotStuck' as const, why, detail });
  if (!agent) return make('agentGone');
  if (!agent.enabled) return make('agentOff');
  if (ap.running) return null;
  if (ap.today.runs >= ap.limits.maxRunsPerDay || ap.today.tokens >= ap.limits.dailyTokenBudget) return make('budget');
  if (ap.blockedReason) return make('noKey', ap.blockedReason);
  if (ap.lastError) return make('failed', ap.lastError);
  return null;
}

/** First match wins: what is broken comes before what is missing. */
export function nextStep(i: NextInput): NextStep {
  const { config, status, apps, board, autopilot } = i;
  if (!i.engineUp) return { kind: 'engineDown' };
  if (!config || !apps || !board) return { kind: 'loading' };
  const connected = isConnected(apps);
  const worked = hasWorked(i);
  const autoOn = !!config.autopilotEnabled;
  if (connected && !config.mcpEnabled) return { kind: 'serverOff' };
  if (status?.enabled && !status.running && status.lastError) return { kind: 'portTaken' };
  if ((connected || autoOn || worked) && config.mcpTradeMode === 'off') return { kind: 'tradingOff' };
  const old = apps.find((a) => a.entry === 'stale');
  if (old) return { kind: 'repair', app: old.id };
  const why = autoOn && autopilot ? stuck(config, autopilot) : null;
  if (why) return why;
  if (!connected && !worked && !autoOn) return { kind: 'pick' };
  if (!worked && autoOn) return { kind: 'firstRun' };
  if (!worked) {
    const app = pasteApp(apps);
    if (!app) return { kind: 'pick' };
    return { kind: 'paste', app: app.id, seen: app.seenAt !== null && app.seenAt >= (app.addedAt ?? 0) };
  }
  const rows = agentForecasts(board) > 0 && (board.byAgent ?? []).every((a) => a.pending >= a.total)
    ? board.recent.filter((r) => r.source === 'mcp' && r.fairValueCents !== null) : [];
  return rows.length ? { kind: 'firstForecast', row: rows[0] } : { kind: 'none' };
}

/** A call older than this is not what the AI is doing now. */
export const LIVE_CALL_MS = 120_000;

export interface AgentLine { text: string; title?: string; tone?: 'warn' | 'loss' | 'busy' }

/** Cents of a YES contract read as a chance: "62%". */
export const chance = (cents: number | null | undefined): string | null =>
  (cents === null || cents === undefined ? null : `${Math.round(cents * 10) / 10}%`);

/**
 * What one AI is doing, in a sentence. Built from the event's fields and never
 * from the engine's English `summary`, so it reads in every language.
 */
export function agentLine(i: {
  agent: McpAgent;
  config: Cfg;
  status: McpStatus | null;
  autopilot: AutopilotStatus | null;
  /** This agent's newest call. */
  call: McpToolCallEvent | null;
  titleOf: (ticker: string) => string | null;
  now: number;
}): AgentLine {
  const { agent, config, status, autopilot, call, now } = i;
  if (!agent.enabled) return { text: 'Switched off.' };
  if (status?.pending.some((o) => (o.agentId ?? DEFAULT_AGENT_ID) === agent.id)) {
    return { text: 'Waiting for your OK on an order.', tone: 'warn' };
  }
  const runsAutopilot = !!config?.autopilotEnabled && (config.autopilotAgentId ?? DEFAULT_AGENT_ID) === agent.id;
  if (call && call.kind === 'call' && now - call.at < LIVE_CALL_MS) {
    // Most titles are questions, and these are not.
    const market = call.ticker ? (i.titleOf(call.ticker) ?? call.ticker).replace(/\?+$/, '') : null;
    const ok = call.outcome === 'ok';
    if (/^(discover|search)_markets$/.test(call.tool ?? '')) return { text: 'Looking for markets...', tone: 'busy' };
    if (/^get_(market|order_book)$/.test(call.tool ?? '') && market) return { text: `Reading ${market}...`, tone: 'busy' };
    if (call.tool === 'record_forecast' && ok && market) {
      const fair = chance(call.fairCents);
      const mid = chance(call.midCents);
      if (fair && mid) return { text: `Forecast on ${market}: ${fair}. Market: ${mid}.` };
      if (fair) return { text: `Forecast on ${market}: ${fair}.` };
    }
    if (call.tool === 'record_forecasts' && ok) return { text: 'Saved its forecasts.' };
    if (call.tool === 'place_order' && ok && market) {
      // Queued is not sent: it may have been rejected, or refused on the re-check.
      if (call.pending) return { text: 'Asked for your OK on an order.' };
      return call.mode === 'live' ? { text: `REAL order on ${market}.`, tone: 'loss' } : { text: `Practice order on ${market}.` };
    }
    if (call.tool === 'place_order' && call.outcome === 'refused') return { text: 'Skipped an order.', title: call.reason ?? undefined };
    return { text: 'Working...', tone: 'busy' };
  }
  if (runsAutopilot) {
    if (autopilot?.running) return { text: 'Working...', tone: 'busy' };
    if (autopilot?.nextRunAt && !autopilot.blockedReason) {
      return { text: `Next run at ${fmtTimeShort(autopilot.nextRunAt)}. Keep Krypt Trader open.` };
    }
  }
  const seen = status?.agents?.find((a) => a.id === agent.id)?.lastSeenAt ?? null;
  if (seen) return { text: `Works when you ask it. Last seen ${fmtRelative(new Date(seen).toISOString())}.` };
  return { text: runsAutopilot ? 'Starting...' : 'Not connected yet.' };
}
