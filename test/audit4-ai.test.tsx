import { render } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ForecastScore, ForecastScoreboard, PaperBook } from '@shared/market';
import { agentRecord, agentRecordFor, goLiveChecklist, currentCaps } from '../src/utils/goLive';
import { AutopilotPanel } from '../src/components/AutopilotPanel';

/**
 * Audit round 5, the AI's record and Autopilot's panel. Each test names the
 * finding it closes and what the screen said before.
 */

// The panel's glass switch measures itself; jsdom has no ResizeObserver.
(globalThis as { ResizeObserver?: unknown }).ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} };

vi.mock('../src/state/AppStateProvider', () => ({
  useApp: () => ({ config: { autopilotEnabled: false, autopilotMission: '' }, refresh: { state: async () => {} } }),
}));
vi.mock('../src/state/TerminalProvider', () => ({
  usePoll: () => ({ data: null, loading: false, error: null, reload: () => {} }),
}));
vi.mock('../src/state/ToastProvider', () => ({
  useToast: () => ({ push: () => {}, success: () => {}, warn: () => {}, error: () => {} }),
}));

const score = (p: Partial<ForecastScore>): ForecastScore => ({
  n: 0, nPaired: 0, brierAi: null, brierAiPaired: null, brierMarket: null, skill: null,
  diffMean: null, diffSe: null, verdict: 'too-few', ...p,
});

const board = (mcp: Partial<ForecastScore> & { nWideSpread?: number }, extra: Record<string, unknown> = {}): ForecastScoreboard => ({
  totalForecasts: 300, pending: 10, resolved: 290, scoredMarkets: 280, minScored: 30,
  overall: score({}),
  bySource: [{ source: 'panel', ...score({}) }, { source: 'mcp', ...score(mcp) }],
  buckets: [],
  byForecaster: [{ source: 'mcp', client: 'claude-code', model: null, total: 200, pending: 0, lastAt: null, open: [], ...score(mcp) }],
  byAgent: [{ agentId: 'res1', total: 200, pending: 0, lastAt: null, ...score(mcp) }],
  recent: [],
  ...extra,
} as ForecastScoreboard);

const paper = (realizedUsd: number): PaperBook => ({
  bankrollUsd: 1000, cashUsd: 1000, realizedUsd, fills: [], positions: [],
});
const agentPaper = { agentId: 'res1', realizedUsd: 4, unrealizedUsd: 1, openPositions: 1, fills: 6 };

describe('ai-usage-1: a winning record is still only a record', () => {
  it('asks for the tick-box even when the agent is ahead with a winning paper book', () => {
    // FAILED before: verdict "beats" with paper P&L up gave needsAck false, so
    // the go-live step read "Ready" in green with nothing to acknowledge. The
    // verdict is re-read after every settlement for every agent; one of
    // twelve no-skill agents reached it 82% of the time.
    const ahead = { n: 140, nPaired: 140, verdict: 'ai-better' as const, skill: 0.06 };
    const all = agentRecord(board(ahead), paper(25));
    expect(all.verdict).toBe('beats');
    expect(all.needsAck).toBe(true);
    expect(all.headline).toBe('Ahead of the market so far (n=140). It could still be luck.');

    const one = agentRecordFor(board(ahead), agentPaper, 'res1');
    expect(one.verdict).toBe('beats');
    expect(one.needsAck).toBe(true);
    expect(one.headline).toBe('Ahead of the market so far (n=140). It could still be luck.');

    const input = {
      config: { accountMode: 'paper' as const, mcpTradeMode: 'paper' as const },
      creds: { current: 'paper' as const, production: { hasApiKey: true, hasRsaKey: true, apiKeyPreview: 'y', fingerprint: 'fp1' } },
      verify: { ok: true, message: 'ok', fingerprint: 'fp1' },
      record: all, caps: currentCaps({}), approval: true, approvalOffAck: false, liveAgentIds: ['default'],
    };
    const step = (recordAck: boolean) => goLiveChecklist({ ...input, recordAck } as never).steps.find((s) => s.id === 'record')!;
    expect(step(false).state).toBe('block');
    expect(step(true).state).toBe('warn');
  });

  it('does not take "ahead" from a backend that says it on fewer events than the scoreboard asks for', () => {
    // FAILED before: "ai-better" at n=35 was shown as beating the market.
    const early = { n: 35, nPaired: 35, verdict: 'ai-better' as const, skill: 0.3 };
    expect(agentRecord(board(early), paper(25)).verdict).toBe('no-edge');
    expect(agentRecordFor(board(early), agentPaper, 'res1').verdict).toBe('no-edge');
    // The bar is the scoreboard's own number when it sends one.
    const at60 = { n: 60, nPaired: 60, verdict: 'ai-better' as const };
    expect(agentRecord(board(at60, { minScoredAhead: 50 }), paper(25)).verdict).toBe('beats');
    expect(agentRecord(board(at60), paper(25)).verdict).toBe('no-edge');
  });
});

describe('ai-usage-2: forecasts on a wide quote are counted, not hidden', () => {
  it('says how many forecasts were left out of the comparison', () => {
    // FAILED before: there was no such count; a forecast made on a 2c/40c
    // quote was scored against 21c as if that had been a price.
    const row = { n: 90, nPaired: 50, verdict: 'indistinguishable' as const, nWideSpread: 40 };
    const note = 'Forecasts not compared with the market, because its bid and ask were too far apart to count as a price: 40.';
    expect(agentRecord(board(row), paper(5)).notes).toContain(note);
    expect(agentRecordFor(board(row), agentPaper, 'res1').notes).toContain(note);
    const none = { n: 50, nPaired: 50, verdict: 'indistinguishable' as const, nWideSpread: 0 };
    expect(agentRecord(board(none), paper(5)).notes.join(' ')).not.toMatch(/too far apart/);
  });
});

describe('ai-usage-4: Autopilot has no news', () => {
  it('says so on the Autopilot panel, before anyone turns it on', () => {
    // FAILED before: nothing on the panel or in the quick setup said that the
    // model cannot read the news, while the suggested mission is markets
    // closing in the next few days.
    (window as unknown as { krypt: unknown }).krypt = { terminal: {}, config: {} };
    const { container } = render(<AutopilotPanel />);
    expect(container.textContent).toContain(
      "Autopilot cannot read the news or the web. It knows nothing after its model's training date, "
      + 'so do not rely on it for markets that turn on recent events.');
  });
});
