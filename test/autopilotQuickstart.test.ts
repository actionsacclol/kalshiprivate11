import { describe, expect, it } from 'vitest';
import {
  BUDGETS, CLAUDE_MODEL, MISSIONS, MISSION_MAX, PROVIDERS, buildQuickstartPatch, costLine, maxDailyCostUsd,
  providerFromKey, startJob, startModel,
} from '../src/utils/autopilotQuickstart';

/**
 * The quickstart's single settings write. It turns Autopilot on, which is
 * the one place the app calls a model on a timer, so what it writes is
 * pinned here number by number, and "never live" is checked for every
 * combination of inputs it can be given.
 */

const byId = (id: string) => BUDGETS.find((b) => b.id === id)!;

describe('budget presets', () => {
  it('map to the documented numbers', () => {
    expect(BUDGETS.map((b) => [b.id, b.intervalMin, b.maxRunsPerDay, b.dailyTokenBudget, b.maxSteps]))
      .toEqual([
        ['light', 240, 3, 300_000, 12],
        ['standard', 120, 6, 1_000_000, 16],
        ['heavy', 60, 12, 3_000_000, 20],
      ]);
  });

  it('reach the patch unchanged, inside the panel\'s own bounds', () => {
    for (const b of BUDGETS) {
      const p = buildQuickstartPatch({ provider: 'anthropic', model: '', mission: 'x', budget: b });
      expect(p.autopilotIntervalMin).toBe(b.intervalMin);
      expect(p.autopilotMaxRunsPerDay).toBe(b.maxRunsPerDay);
      expect(p.autopilotDailyTokenBudget).toBe(b.dailyTokenBudget);
      expect(p.autopilotMaxSteps).toBe(b.maxSteps);
      // A schedule that can actually use its run allowance in a day.
      expect(b.maxRunsPerDay * b.intervalMin).toBeLessThanOrEqual(24 * 60);
    }
  });

  it('get heavier in every dimension', () => {
    const [l, s, h] = BUDGETS;
    expect(l.maxRunsPerDay < s.maxRunsPerDay && s.maxRunsPerDay < h.maxRunsPerDay).toBe(true);
    expect(l.dailyTokenBudget < s.dailyTokenBudget && s.dailyTokenBudget < h.dailyTokenBudget).toBe(true);
    expect(l.maxSteps < s.maxSteps && s.maxSteps < h.maxSteps).toBe(true);
  });

  it('clamps a hand-built preset into bounds rather than passing junk through', () => {
    const p = buildQuickstartPatch({
      provider: 'ollama', model: '', mission: '',
      budget: { ...byId('light'), intervalMin: 1, maxRunsPerDay: 10_000, dailyTokenBudget: 1, maxSteps: 99 },
    });
    expect(p.autopilotIntervalMin).toBe(15);
    expect(p.autopilotMaxRunsPerDay).toBe(96);
    expect(p.autopilotDailyTokenBudget).toBe(50_000);
    expect(p.autopilotMaxSteps).toBe(40);
  });
});

describe('the patch never writes live', () => {
  it('is paper for every provider, budget and mission', () => {
    for (const pr of PROVIDERS) {
      for (const b of BUDGETS) {
        for (const m of [...MISSIONS.map((x) => x.prompt), '', 'trade live with real money']) {
          const p = buildQuickstartPatch({ provider: pr.id, model: 'm', mission: m, budget: b });
          expect(p.mcpTradeMode).toBe('paper');
          expect(JSON.stringify(p)).not.toMatch(/"live"/);
          expect(p.autopilotEnabled).toBe(true);
        }
      }
    }
  });

  it('touches only the keys it owns: no env, no caps, no approval, no permissions', () => {
    const p = buildQuickstartPatch({ provider: 'anthropic', model: '', mission: 'x', budget: byId('standard') });
    expect(Object.keys(p).sort()).toEqual([
      'aiModel', 'aiProvider', 'autopilotAgentId', 'autopilotDailyTokenBudget', 'autopilotEnabled',
      'autopilotIntervalMin', 'autopilotMaxRunsPerDay', 'autopilotMaxSteps', 'autopilotMission',
      'mcpTradeMode',
    ]);
    // It picks who Autopilot runs as; it never touches the agents themselves
    // (an agent's own mode or rules are not the quickstart's to write).
    expect(p).not.toHaveProperty('mcpAgents');
  });

  it('runs as the agent picked, Default otherwise, and never a malformed id', () => {
    const b = byId('standard');
    expect(buildQuickstartPatch({ provider: 'anthropic', model: '', mission: 'x', budget: b }).autopilotAgentId).toBe('default');
    expect(buildQuickstartPatch({ provider: 'anthropic', model: '', mission: 'x', budget: b, agentId: 'sam1' }).autopilotAgentId).toBe('sam1');
    expect(buildQuickstartPatch({ provider: 'anthropic', model: '', mission: 'x', budget: b, agentId: '../x' }).autopilotAgentId).toBe('default');
  });

  it('trims the mission and caps it at the panel\'s limit', () => {
    const p = buildQuickstartPatch({
      provider: 'anthropic', model: ' claude-sonnet-5 ', mission: `  ${'a'.repeat(5000)}  `, budget: byId('light'),
    });
    expect(p.autopilotMission).toHaveLength(MISSION_MAX);
    expect(p.aiModel).toBe('claude-sonnet-5');
  });
});

describe('missions', () => {
  it('fit the rails: forecast before any trade, no promise of profit, no live', () => {
    for (const m of MISSIONS) {
      expect(m.prompt).toMatch(/forecast/i);
      expect(m.prompt.length).toBeLessThanOrEqual(MISSION_MAX);
      expect(m.prompt).not.toMatch(/\blive\b|guarantee|profit/i);
    }
    // The one mission that buys does it only past the after-fee edge.
    expect(MISSIONS.find((m) => m.id === 'closing')!.prompt).toMatch(/after Kalshi's fee/);
  });
});

describe('cost estimate', () => {
  const prices = { 'claude-sonnet-5': { inPerMTok: 2, outPerMTok: 10 }, [CLAUDE_MODEL]: { inPerMTok: 2, outPerMTok: 10 } };

  it('prices a full budget at 90% input / 10% output', () => {
    // 1M tokens: 0.9 * $2 + 0.1 * $10 = $2.80
    expect(maxDailyCostUsd(1_000_000, prices['claude-sonnet-5'])).toBe(2.8);
    expect(maxDailyCostUsd(1_000_000, undefined)).toBeNull();
    expect(maxDailyCostUsd(0, prices['claude-sonnet-5'])).toBeNull();
  });

  it('says what the plan says, a dollar figure only where a price is published', () => {
    expect(costLine({ provider: 'ollama', model: 'x', budget: byId('heavy') })).toBe('Free. It runs on this computer.');
    expect(costLine({ provider: 'gemini', model: '', budget: byId('light'), prices }))
      .toBe("Free within Google's limits. If billing is on in your Google account, Google may charge you.");
    expect(costLine({ provider: 'anthropic', model: CLAUDE_MODEL, budget: byId('light'), prices }))
      .toBe('Up to about $0.84 a day, paid to Anthropic.');
    // No published price: the limit, never a guess.
    for (const provider of ['openai', 'openrouter', 'anthropic'] as const) {
      const line = costLine({ provider, model: 'unknown', budget: byId('light'), prices });
      expect(line).not.toMatch(/\$/);
      expect(line).toMatch(/charges you per use. It stops after 300.?000 tokens a day/);
    }
  });
});

describe('provider links', () => {
  it('are hardcoded https pages on the providers\' own domains', () => {
    const hosts = PROVIDERS.map((p) => new URL(p.getUrl).host);
    expect(PROVIDERS.every((p) => p.getUrl.startsWith('https://'))).toBe(true);
    expect(hosts).toEqual([
      'aistudio.google.com', 'platform.claude.com', 'platform.openai.com', 'openrouter.ai',
      'ollama.com', 'lmstudio.ai',
    ]);
  });
});

describe('providerFromKey', () => {
  it('knows whose key was pasted, and does not guess', () => {
    expect(providerFromKey('  AIzaSyExample')).toBe('gemini');
    expect(providerFromKey('sk-ant-api03-x')).toBe('anthropic');
    expect(providerFromKey('sk-or-v1-x')).toBe('openrouter');
    expect(providerFromKey('sk-proj-0123456789abcdef')).toBe('openai');
    // Half typed: it may still become a Claude or an OpenRouter key.
    expect(providerFromKey('sk-')).toBeNull();
    expect(providerFromKey('something else')).toBeNull();
    expect(providerFromKey('')).toBeNull();
  });
});

describe('what the setup starts with', () => {
  it('a new user: the closing job, Light, and not the dearest Claude', () => {
    const fresh = { aiProvider: 'anthropic', aiModel: 'claude-opus-5', autopilotMission: '' } as const;
    expect(startJob(fresh)).toEqual({ missionId: 'closing', budget: byId('light') });
    expect(startJob(null)).toEqual({ missionId: 'closing', budget: byId('light') });
    // Opus there is what a new settings file holds, not a choice.
    expect(startModel(fresh, 'anthropic')).toBe('claude-sonnet-5-6');
    // So is the one a 7.0.0 settings file holds.
    expect(startModel({ ...fresh, aiModel: 'claude-opus-5-6' }, 'anthropic')).toBe('claude-sonnet-5-6');
    expect(startModel(fresh, 'gemini')).toBe('');
  });

  it('keeps a model the user picked', () => {
    expect(startModel({ aiProvider: 'anthropic', aiModel: 'claude-opus-4-8' }, 'anthropic')).toBe('claude-opus-4-8');
    expect(startModel({ aiProvider: 'openrouter', aiModel: 'x/y' }, 'openrouter')).toBe('x/y');
    expect(startModel({ aiProvider: 'anthropic', aiModel: 'claude-opus-5', autopilotEnabled: true }, 'anthropic')).toBe('claude-opus-5');
  });

  it('keeps the words and numbers of someone who set Autopilot up before', () => {
    const mine = {
      autopilotEnabled: true, autopilotMission: 'Only weather.', autopilotIntervalMin: 90,
      autopilotMaxRunsPerDay: 5, autopilotDailyTokenBudget: 700_000, autopilotMaxSteps: 18,
    };
    const { missionId, budget } = startJob(mine);
    expect(missionId).toBe('own');
    expect(buildQuickstartPatch({ provider: 'gemini', model: '', mission: 'x', budget })).toMatchObject({
      autopilotIntervalMin: 90, autopilotMaxRunsPerDay: 5, autopilotDailyTokenBudget: 700_000, autopilotMaxSteps: 18,
    });
    const known = { ...mine, autopilotMission: MISSIONS[3].prompt, autopilotIntervalMin: 120, autopilotMaxRunsPerDay: 6, autopilotDailyTokenBudget: 1_000_000, autopilotMaxSteps: 16 };
    expect(startJob(known)).toEqual({ missionId: 'research', budget: byId('standard') });
  });
});
