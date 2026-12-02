import { describe, expect, it } from 'vitest';
import type { TraderConfig } from '@shared/types';
import { armedEngines, runningEngines, stopAllPatch } from '../src/utils/liveEngines';

/**
 * "Stop all" must stop ALL. The 15m banner's old "Stop all trading" turned off
 * the main bot and 15m real orders and said "All trading stopped" while AI
 * agents, Autopilot, scripts and the perps farmer kept placing orders. These
 * pin that the patch reaches every engine the app knows about, in either
 * account mode.
 */

const everythingOn: Partial<TraderConfig> = {
  accountMode: 'live',
  enableTrading: true,
  crypto15mEnabled: true,
  crypto15mLive: true,
  crypto15mRunners: null,
  mcpEnabled: true,
  mcpTradeMode: 'live',
  autopilotEnabled: true,
  scriptsLiveEnabled: true,
  scriptsPaperMode: false,
  perpsFarmEnabled: true,
  mcpAgents: [{ id: 'default', name: 'Default', enabled: true, mode: 'live' }] as never,
};

describe('stopAllPatch', () => {
  it('leaves nothing armed or running, in Live or in Paper', () => {
    expect(armedEngines(everythingOn).length).toBeGreaterThan(3);
    const after = { ...everythingOn, ...stopAllPatch() };
    expect(armedEngines(after)).toEqual([]);
    expect(runningEngines(after)).toEqual([]);
    const paper = { ...everythingOn, accountMode: 'paper' as const };
    expect(runningEngines({ ...paper, ...stopAllPatch() })).toEqual([]);
  });

  it('covers every engine armedEngines can name (a new engine must be added to both)', () => {
    const armedIds = new Set(armedEngines(everythingOn).map((e) => e.id));
    const runningIds = new Set(runningEngines(everythingOn).map((e) => e.id));
    for (const id of armedIds) expect(runningIds.has(id)).toBe(true);
  });

  it('is switches only — it never touches accountMode, caps, agents or the 15m runners', () => {
    const keys = Object.keys(stopAllPatch()).sort();
    expect(keys).toEqual([
      'autopilotEnabled', 'crypto15mEnabled', 'crypto15mLive', 'enableTrading',
      'mcpAllowLiveSwitches', 'mcpTradeMode', 'perpsFarmEnabled', 'scriptsLiveEnabled',
    ]);
  });

  it('takes away the way an agent could switch the engines back on', () => {
    // Trade mode off alone left update_engine_config open to an agent the
    // user had allowed to change live switches: it could re-arm everything.
    expect(stopAllPatch().mcpAllowLiveSwitches).toBe(false);
  });
});

describe('runningEngines', () => {
  it('counts paper engines too: Stop all in Paper means the paper engines', () => {
    const ids = runningEngines({ accountMode: 'paper', crypto15mEnabled: true, enableTrading: true })
      .map((e) => e.id);
    expect(ids).toEqual(['bot', '15m']);
  });

  it('agents with no way in (no MCP server, no Autopilot) are not running', () => {
    expect(runningEngines({ mcpTradeMode: 'paper', mcpEnabled: false, autopilotEnabled: false })).toEqual([]);
    expect(runningEngines({ mcpTradeMode: 'off', mcpEnabled: true })).toEqual([]);
    expect(runningEngines({ mcpTradeMode: 'paper', mcpEnabled: true }).map((e) => e.id)).toEqual(['agents']);
  });

  it('nothing on is an empty list, so the button hides', () => {
    expect(runningEngines({})).toEqual([]);
    expect(runningEngines(null)).toEqual([]);
  });
});
