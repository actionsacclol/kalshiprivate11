import type { TraderConfig } from './types';

/**
 * The ONE patch "Stop all" writes: every arm off, in one config write.
 *
 * The 15m banner's "Stop all trading" used to turn off the main bot and 15m
 * real orders and toast "All trading stopped" — while AI agents, Autopilot,
 * scripts and the perps farmer kept placing orders. Every arm armedEngines /
 * runningEngines knows about is here, so a new engine added there and not
 * here fails test/stopAll.test.ts. Applied by main (`trading:stopAll`), which
 * reports a backend that did not confirm it instead of a success toast.
 *
 * Only switches, never positions: exits keep being managed where an engine
 * manages them (the 15m enabled flag gates ENTRIES; open 15m positions are
 * still stopped out and settled). Resuming is deliberately per engine, from
 * its own page: a one-click "resume all" would re-arm live switches the user
 * may have forgotten were on.
 */
export function stopAllPatch(): Partial<TraderConfig> {
  return {
    enableTrading: false,
    crypto15mEnabled: false,
    crypto15mLive: false,
    mcpTradeMode: 'off',
    autopilotEnabled: false,
    scriptsLiveEnabled: false,
    perpsFarmEnabled: false,
    // With the agents' trade mode off, an agent the user had allowed to
    // change live switches could still call update_engine_config and turn
    // every engine above back on — real money, under a toast saying it was
    // all stopped. Stopping revokes that; granting it again is on purpose.
    mcpAllowLiveSwitches: false,
  };
}
