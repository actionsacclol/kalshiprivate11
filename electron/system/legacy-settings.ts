/**
 * Load-time migration for settings written by versions that had features
 * since removed.
 *
 * Kept out of settings-store.ts for the same reason sanitize.ts is kept out of
 * ipc.ts: settings-store imports `electron`, which cannot load in a test
 * process, and a migration that only ever runs against a real user's
 * settings.json is exactly the code that must not go untested.
 */
import type { TraderConfig } from '../../shared/types';
import { cleanAgents, DEFAULT_AGENT_ID, isValidAgentId } from '../../shared/agents';

/**
 * Built-in strategy presets that no longer exist. A settings.json written
 * while one was applied still names it as activeProfileId — an id nothing can
 * resolve any more, so the Strategies page would show no strategy active while
 * the state insists one is. Normalized to null on load.
 */
export const REMOVED_PRESET_IDS: ReadonlySet<string> = new Set([
  'krypt-edge', 'krypt-sports-momentum', 'krypt-crypto-whale', 'krypt-secret',
]);

/**
 * Config keys of removed features. The store spreads whatever the file holds
 * over the defaults, so without this a stale key survives every load and is
 * pushed to the backend forever.
 *
 * gamblingMode was the "Secret Strategy": it skipped every gate and traded each
 * fresh signal on a random roll.
 */
const REMOVED_CONFIG_KEYS = [
  'gamblingMode', 'gamblingTradeProbability',
  // The Kalshi environment switch (demo | production), replaced by
  // accountMode — read once by migrateAccountMode below, then dropped.
  'kalshiEnv',
  // The agents' own paper bankroll, replaced by the one paperBankrollUsd.
  'mcpPaperBankrollUsd',
] as const;

/**
 * Kalshi's demo exchange is gone from the app; Paper replaced it. A stored
 * config from before has `kalshiEnv` and no `accountMode`:
 *
 *   production -> live   an existing live trader keeps trading exactly as
 *                        before; every per-engine live switch is left as it was
 *   demo / none -> paper practice stays practice, now on real prices
 *
 * Idempotent: a config that already names accountMode keeps it (and anything
 * but the exact word 'live' is paper). Demo credential files are not touched
 * — they are the user's files — but nothing reads them again.
 *
 * Only the user's own stored config (`live`) may come out Live from an old
 * `kalshiEnv`. A profile snapshot, a replace or a patch that lacks
 * accountMode lands on Paper: nothing but the running config's own history,
 * or the user's Go live, may arm real money.
 */
export function migrateAccountMode(src: Record<string, unknown>, live = false): void {
  if (src.accountMode !== 'live' && src.accountMode !== 'paper') {
    src.accountMode = !('accountMode' in src) && live && src.kalshiEnv === 'production'
      ? 'live' : 'paper';
  }
  if (typeof src.paperBankrollUsd !== 'number' || !Number.isFinite(src.paperBankrollUsd)) {
    const old = src.mcpPaperBankrollUsd;
    if (typeof old === 'number' && Number.isFinite(old) && old > 0) src.paperBankrollUsd = old;
    else delete src.paperBankrollUsd;
  }
}

/**
 * The gates the Secret Strategy threw open (confidence 0, edge -1000, entry
 * 1..99c, contrarian off). While gambling mode was on they were never
 * consulted — the random roll replaced them — so in a config that still says
 * gamblingMode: true they are leftovers, not a choice. Dropping only the flag
 * would leave them in force and turn a 10% coin flip into "trade every
 * signal". So they are raised back to at least the defaults; a value the user
 * had set stricter than that is kept.
 */
const GAMBLING_OPENED_FLOORS = [
  'minConfidenceWhale', 'minConfidenceMomentum',
  'minEdgePtsWhale', 'minEdgePtsMomentum', 'minEntryPriceCents',
] as const;

export function normalizeActiveProfileId(id: unknown): string | null {
  if (typeof id !== 'string' || !id) return null;
  return REMOVED_PRESET_IDS.has(id) ? null : id;
}

/**
 * Merge a stored config (the live one, or a saved profile's snapshot) over the
 * defaults with every removed key dropped.
 *
 * `live` marks the running config rather than a profile snapshot: a running
 * config that had gambling on is also disarmed (enableTrading false). The bot
 * the user armed was a coin flip; after this release it would be a different
 * bot trading the same money, and re-arming is the user's call to make, not a
 * migration's.
 */
export function migrateConfig(
  raw: unknown,
  defaults: TraderConfig,
  opts: { live?: boolean } = {},
): TraderConfig {
  const src: Record<string, unknown> =
    raw && typeof raw === 'object' ? { ...(raw as Record<string, unknown>) } : {};
  const gamblingWasOn = src.gamblingMode === true;
  // The two signal switches default to off since 7.0.0. A settings file from
  // before that which does not name them had them ON, so an upgrade must not
  // switch a running bot's signals off behind its owner's back.
  if (opts.live) {
    for (const k of ['tradeWhales', 'tradeMomentum'] as const) {
      if (typeof src[k] !== 'boolean') src[k] = true;
    }
  }
  migrateAccountMode(src, opts.live === true);
  for (const k of REMOVED_CONFIG_KEYS) delete src[k];
  if (gamblingWasOn) {
    const num = (v: unknown): number | null =>
      (typeof v === 'number' && Number.isFinite(v) ? v : null);
    for (const k of GAMBLING_OPENED_FLOORS) {
      const v = num(src[k]);
      src[k] = v === null ? defaults[k] : Math.max(v, defaults[k]);
    }
    const hi = num(src.maxEntryPriceCents);
    src.maxEntryPriceCents = hi === null
      ? defaults.maxEntryPriceCents : Math.min(hi, defaults.maxEntryPriceCents);
    src.contrarianOnly = src.contrarianOnly === true || defaults.contrarianOnly;
    if (opts.live) src.enableTrading = false;
  }
  // Named agents. A file with NO list is from before agents existed: its
  // Default inherits that file's own trade mode, so a user whose agents were
  // live is still live — rather than the defaults' paper Default, which
  // would quietly change what an upgrade did. A list that exists is cleaned
  // on every write (patch, replace, load), so a renderer bug or a hand-edited
  // settings.json can't store an agent the backend would have to distrust.
  const mode = typeof src.mcpTradeMode === 'string' ? src.mcpTradeMode : defaults.mcpTradeMode;
  src.mcpAgents = cleanAgents('mcpAgents' in src ? src.mcpAgents : undefined, mode);
  const apId = String(src.autopilotAgentId ?? '').trim().toLowerCase();
  src.autopilotAgentId = isValidAgentId(apId) ? apId : DEFAULT_AGENT_ID;
  return { ...defaults, ...src } as TraderConfig;
}
