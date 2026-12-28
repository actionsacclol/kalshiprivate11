import type { AccountMode, TraderConfig } from '@shared/types';
import { agentsOf, DEFAULT_AGENT_ID } from '@shared/agents';
import { c15RealOrderRunners } from './c15Live';

/**
 * Which engines place orders on their own, read from config alone.
 *
 * The app has six arm switches on five pages: the main bot (TopBar), the
 * 15-minute executor and its Multi-Run runners, the user's AI agents (and
 * Autopilot, which trades through them), scripts, and the perps farmer. The
 * one app-wide status used to read only the first, so the sidebar said PAUSED
 * while agents or scripts were placing real orders; and switching to real
 * money asked about the main bot while every other arm silently became real
 * money too. Both now read this one list, so a new engine is added once.
 *
 * Config only, on purpose: it is already in the renderer, so the status costs
 * no backend poll. It answers "is it armed to place orders", not "did it
 * place one" — an armed engine with nothing to do is still one switch away
 * from spending.
 */

export type EngineId = 'bot' | '15m' | 'agents' | 'scripts' | 'perps';

export interface ArmedEngine {
  id: EngineId;
  /** For the compact status pill: "15m". */
  short: string;
  /** For a tooltip or a confirm: what it is and how it's armed. */
  label: string;
}

type Cfg = Partial<TraderConfig> | null | undefined;

/** Engines armed to place orders by themselves in account mode `mode`
 *  (default: the config's own). In Paper those orders are paper; see
 *  `isRealMoney`. */
export function armedEngines(c: Cfg, mode: AccountMode | undefined = c?.accountMode): ArmedEngine[] {
  if (!c) return [];
  const out: ArmedEngine[] = [];
  if (c.enableTrading) {
    out.push({ id: 'bot', short: 'bot', label: 'Main bot: auto-trading on' });
  }
  // Same gate as the backend's run_tick, via c15Live: Live mode, the 15m
  // engine on AND its "Real orders (LIVE)" master on. A runner set to live with
  // the master off places nothing (the master can only be narrowed by a
  // runner), so counting it here would claim real trading that isn't happening.
  // `mode` may differ from the config's own (the Go live confirm asks "what
  // would be live there?"), so evaluate the rule in `mode`.
  const c15Live = c15RealOrderRunners({ ...c, accountMode: mode });
  if (c15Live === null) {
    out.push({ id: '15m', short: '15m', label: '15-minute crypto: Real orders (LIVE)' });
  } else if (c15Live.length) {
    const live = c15Live.length;
    out.push({
      id: '15m', short: '15m',
      label: `15-minute crypto: ${live} live runner${live === 1 ? '' : 's'}`,
    });
  }
  // Autopilot trades through the same agent tools, so it needs no MCP
  // listener. Live means: the global trade mode live AND at least one enabled
  // named agent set to live that can reach the app — any of them through the
  // MCP server, or Autopilot's own agent. A global "live" whose agents are
  // all on paper spends nothing, and saying LIVE then would be a false alarm
  // that teaches the user to ignore the real one.
  const live = agentsOf(c).filter((a) => a.enabled && a.mode === 'live');
  const reach = c.mcpTradeMode !== 'live' ? []
    : c.mcpEnabled ? live
      : c.autopilotEnabled ? live.filter((a) => a.id === (c.autopilotAgentId || DEFAULT_AGENT_ID))
        : [];
  if (reach.length) {
    const approval = c.mcpLiveApproval === false
      ? 'approval OFF'
      : 'each order waits for your approval';
    const names = reach.map((a) => a.name);
    const who = names.length <= 3 ? names.join(', ') : `${names.slice(0, 3).join(', ')} +${names.length - 3}`;
    out.push({
      id: 'agents', short: 'agents',
      label: `AI agents LIVE: ${who} (${approval}${c.autopilotEnabled ? ', Autopilot on' : ''})`,
    });
  }
  if (c.scriptsLiveEnabled && !c.scriptsPaperMode) {
    out.push({ id: 'scripts', short: 'scripts', label: 'Your strategies: on, not kept on paper' });
  }
  if (c.perpsFarmEnabled) {
    out.push({ id: 'perps', short: 'perps', label: 'Perps volume farmer' });
  }
  return out;
}

/**
 * Every engine switched on to open positions by itself, in EITHER account
 * mode — what "Stop all" has to reach. armedEngines answers a narrower
 * question (what spends real money); a user who presses Stop all in Paper
 * means the paper engines too.
 */
export function runningEngines(c: Cfg): ArmedEngine[] {
  if (!c) return [];
  const out: ArmedEngine[] = [];
  if (c.enableTrading) out.push({ id: 'bot', short: 'bot', label: 'Main bot' });
  if (c.crypto15mEnabled) out.push({ id: '15m', short: '15m', label: '15-minute crypto' });
  // Agents trade through the MCP server or Autopilot; with neither, a trade
  // mode of paper/live reaches nothing.
  if ((c.mcpTradeMode ?? 'paper') !== 'off' && (c.mcpEnabled || c.autopilotEnabled)) {
    out.push({ id: 'agents', short: 'agents', label: c.autopilotEnabled ? 'AI agents and Autopilot' : 'AI agents' });
  } else if (c.autopilotEnabled) {
    out.push({ id: 'agents', short: 'agents', label: 'Autopilot' });
  }
  if (c.scriptsLiveEnabled) out.push({ id: 'scripts', short: 'scripts', label: 'Your strategies' });
  if (c.perpsFarmEnabled) out.push({ id: 'perps', short: 'perps', label: 'Perps volume farmer' });
  return out;
}

// The patch itself lives in shared/ because main applies it: Stop all goes
// through `trading:stopAll`, which reports a backend that never confirmed it.
export { stopAllPatch } from '@shared/stopAll';

/** Remote trading is not an engine — nothing trades until the user sends an
 *  order and its confirmation code — but it is an arm that becomes real money
 *  with the account mode, so the Go live confirm names it. */
export function remoteTradingArmed(c: Cfg): boolean {
  return !!c?.remoteTradingEnabled && !!(c.remoteDiscordEnabled || c.remoteTelegramEnabled);
}

export function isRealMoney(c: Cfg): boolean {
  return c?.accountMode === 'live';
}

/** Every arm that becomes real money the moment the app goes Live, one line
 *  each, for the Go live confirm. A confirm that named only the main bot
 *  would let the 15m executor (paper until then) and live-set agents start
 *  spending unasked. */
export function liveSwitchLines(c: Cfg): string[] {
  const lines = armedEngines(c, 'live').map((e) => e.label);
  if (remoteTradingArmed(c)) {
    lines.push('Remote trading from Discord / Telegram (each order still needs its code)');
  }
  return lines;
}

/** The same, as one block of text. */
export function liveSwitchMessage(c: Cfg): string {
  const lines = liveSwitchLines(c).map((l) => `  • ${l}`);
  const head = 'Switch to LIVE (real money)?';
  if (!lines.length) {
    return `${head}\n\nNothing is armed to trade on its own. Orders you place in Live use real funds.`;
  }
  return `${head}\n\nThese are armed and will use REAL money as soon as you switch:\n`
    + `${lines.join('\n')}\n\nCancel and turn any of them off first if that is not what you want.`;
}
