import { describe, expect, it } from 'vitest';
import type { TraderConfig } from '@shared/types';
import type { AutopilotStatus, ForecastScoreboard, McpActivity, McpStatus, McpToolCallEvent } from '@shared/market';
import type { AiAppState } from '@shared/aiApps';
import { agentsOf } from '@shared/agents';
import { agentLine, nextStep, type NextInput } from '../src/utils/agentNext';
import { firstMessage } from '../src/utils/firstMessage';

/** What the AI Agents page says to do next, and what it says an AI is doing. */

const cfg = (p: Partial<TraderConfig> = {}): Partial<TraderConfig> => ({ mcpEnabled: true, mcpTradeMode: 'paper', ...p });
const app = (p: Partial<AiAppState> = {}): AiAppState => ({ id: 'cursor', found: true, entry: 'none', addedAt: null, seenAt: null, ...p });
const board = (total = 0, pending = total): ForecastScoreboard => ({
  byAgent: total ? [{ agentId: 'default', total, pending }] : [],
  recent: total ? [{ id: 1, source: 'mcp', ticker: 'T', title: 'Rain?', fairValueCents: 62, marketMidCents: 55 }] : [],
} as unknown as ForecastScoreboard);
const auto = (p: Record<string, unknown> = {}): AutopilotStatus => ({
  enabled: true, running: false, lastError: null, blockedReason: null, nextRunAt: null, provider: 'gemini',
  today: { runs: 0, tokens: 0, costUsd: null }, limits: { intervalMin: 60, maxRunsPerDay: 3, dailyTokenBudget: 1000, maxSteps: 12 },
  runs: [], ...p,
} as unknown as AutopilotStatus);
const on = { entry: 'current' as const, addedAt: 100 };
const base: NextInput = {
  engineUp: true, config: cfg(), status: { enabled: true, running: true, lastError: null, pending: [] } as unknown as McpStatus,
  apps: [app()], board: board(), activity: { orders: [] } as unknown as McpActivity, autopilot: auto({ enabled: false }),
};
const kind = (p: Partial<NextInput>): string => {
  const s = nextStep({ ...base, ...p });
  return s.kind === 'autopilotStuck' ? `stuck:${s.why}` : s.kind;
};

describe('the next step', () => {
  it.each<[string, Partial<NextInput>, string]>([
    ['the engine is off', { engineUp: false, apps: null }, 'engineDown'],
    ['nothing is loaded', { apps: null }, 'loading'],
    ['the scoreboard is not loaded', { board: null }, 'loading'],
    ['connected, server off', { apps: [app(on)], config: cfg({ mcpEnabled: false }) }, 'serverOff'],
    ['never connected, server off', { config: cfg({ mcpEnabled: false }) }, 'pick'],
    ['port taken', { status: { enabled: true, running: false, lastError: 'taken', pending: [] } as unknown as McpStatus }, 'portTaken'],
    ['trading off', { apps: [app(on)], config: cfg({ mcpTradeMode: 'off' }) }, 'tradingOff'],
    ['trading off and nothing connected', { config: cfg({ mcpTradeMode: 'off' }) }, 'pick'],
    ['an old entry', { apps: [app({ entry: 'stale', addedAt: 1 })], board: board(3) }, 'repair'],
    ['nothing yet', {}, 'pick'],
    ['connected and silent', { apps: [app(on)] }, 'paste'],
    ['Autopilot on, nothing yet', { config: cfg({ autopilotEnabled: true }), autopilot: auto() }, 'firstRun'],
    ['first forecast waits for its market', { apps: [app(on)], board: board(1) }, 'firstForecast'],
    ['one market has ended', { apps: [app(on)], board: board(4, 3) }, 'none'],
    ['only orders', { apps: [app(on)], activity: { orders: [{}] } as unknown as McpActivity }, 'none'],
  ])('%s', (_n, p, want) => { expect(kind(p)).toBe(want); });

  it.each<[string, Partial<TraderConfig>, Record<string, unknown>, string]>([
    ['agent deleted', { autopilotAgentId: 'gone' }, { blockedReason: 'x' }, 'stuck:agentGone'],
    ['no key', {}, { blockedReason: 'No Gemini key' }, 'stuck:noKey'],
    ['runs used up', {}, { blockedReason: 'x', today: { runs: 3, tokens: 0, costUsd: null } }, 'stuck:budget'],
    ['tokens used up', {}, { today: { runs: 1, tokens: 1000, costUsd: null } }, 'stuck:budget'],
    ['last run failed', {}, { lastError: 'bad key' }, 'stuck:failed'],
    ['failed before, running again', {}, { lastError: 'bad key', running: true }, 'firstRun'],
  ])('Autopilot: %s', (_n, c, a, want) => {
    expect(kind({ config: cfg({ autopilotEnabled: true, ...c }), autopilot: auto(a) })).toBe(want);
  });

  it('gives the first message to the app added last, and knows an old sighting does not count', () => {
    const apps = [app({ ...on, seenAt: 150 }), app({ id: 'zed', entry: 'current', addedAt: 200, seenAt: 150 })];
    expect(nextStep({ ...base, apps })).toEqual({ kind: 'paste', app: 'zed', seen: false });
    apps[1].seenAt = 250;
    expect(nextStep({ ...base, apps })).toEqual({ kind: 'paste', app: 'zed', seen: true });
  });
});

describe('what an AI is doing', () => {
  const agent = agentsOf(cfg())[0];
  const call = (p: Partial<McpToolCallEvent>): McpToolCallEvent => ({
    v: 1, kind: 'call', at: 1000, client: 'x', transport: null, model: null, tool: null, outcome: 'ok', reason: null,
    durationMs: 1, summary: 'english', ticker: 'KX', fairCents: null, edgeCents: null, midCents: null, side: null, mode: 'paper', ...p,
  } as McpToolCallEvent);
  const line = (c: Partial<McpToolCallEvent> | null, p: Partial<Parameters<typeof agentLine>[0]> = {}) => agentLine({
    agent, config: cfg(), status: null, autopilot: null, call: c && call(c), titleOf: () => 'Rain in New York?', now: 2000, ...p,
  }).text;

  it.each<[Partial<McpToolCallEvent>, string]>([
    [{ tool: 'discover_markets' }, 'Looking for markets...'],
    [{ tool: 'get_market' }, 'Reading Rain in New York...'],
    // Tenths are kept: Kalshi quotes them, and 0.4 rounded to a whole percent is "0%".
    [{ tool: 'record_forecast', fairCents: 62.4, midCents: 55 }, 'Forecast on Rain in New York: 62.4%. Market: 55%.'],
    [{ tool: 'record_forecast', fairCents: 62 }, 'Forecast on Rain in New York: 62%.'],
    [{ tool: 'record_forecasts' }, 'Saved its forecasts.'],
    [{ tool: 'place_order' }, 'Practice order on Rain in New York.'],
    [{ tool: 'place_order', mode: 'live' }, 'REAL order on Rain in New York.'],
    [{ tool: 'place_order', mode: 'live', pending: true }, 'Asked for your OK on an order.'],
    [{ tool: 'place_order', outcome: 'refused' }, 'Skipped an order.'],
    [{ tool: 'get_status' }, 'Working...'],
  ])('%j', (c, want) => { expect(line(c)).toBe(want); });

  it('an old call is not what it is doing now, and a waiting order comes first', () => {
    expect(line({ tool: 'get_status' }, { now: 500_000 })).toBe('Not connected yet.');
    const status = { pending: [{ agentId: 'default' }], agents: [] } as unknown as McpStatus;
    expect(line({ tool: 'get_status' }, { status })).toBe('Waiting for your OK on an order.');
    expect(line(null, { agent: { ...agent, enabled: false }, status })).toBe('Switched off.');
  });

  it('Autopilot says when it runs next', () => {
    const p = { config: cfg({ autopilotEnabled: true }), autopilot: auto({ nextRunAt: '2026-12-24T10:00:00Z' }) };
    expect(line(null, p)).toMatch(/^Next run at .+\. Keep Krypt Trader open\.$/);
    expect(line(null, { ...p, autopilot: auto({ running: true }) })).toBe('Working...');
  });
});

describe('the first message', () => {
  it('asks for forecasts, promises nothing, and never asks for an order when it could be real', () => {
    expect(firstMessage(true)).toMatch(/may place one practice order of up to 10 contracts/);
    expect(firstMessage(false)).toContain('4. Do not place any orders.');
    expect(firstMessage(false)).not.toMatch(/practice order/);
    for (const m of [firstMessage(true), firstMessage(false)]) expect(m).not.toMatch(/profit|guarantee|win/i);
    expect(firstMessage(true, 'krypt-trader-sam')).toMatch(/^Use krypt-trader-sam\./);
  });
});
