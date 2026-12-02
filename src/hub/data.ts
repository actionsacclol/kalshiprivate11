import type { AccountSnapshot, BotPosition, ScannerStats, SignalRow, TraderConfig } from '@shared/types';
import type { AutopilotStatus, ForecastScoreboard } from '@shared/market';
import type { SavedBacktest } from './library';
import { sessionPnlOf } from './payday';

/** Everything a hub scene reads, straight from `useApp()`. Kept in its own
 *  three-free module so the stage (in the page bundle's lazy chunk) and every
 *  scene agree on one shape.
 *
 *  The Agent Hub is READ-ONLY. A scene gets this snapshot (plus the activity
 *  bus's past-tense events, see state/activity.ts) and nothing else: no
 *  `window.krypt`, no order path, no settings writes. What it draws is what
 *  already happened. The stage adds two cheap reads: the saved backtest
 *  results (library.ts, cached) and, for the Spaceship's bridge, the
 *  Autopilot status (in-memory + local SQLite, see HubStage). */
export interface HubData {
  signals: SignalRow[];
  positions: BotPosition[];
  account: AccountSnapshot | null;
  scannerStats: ScannerStats | null;
  config?: TraderConfig | null;
  /** Last SAVED backtest per strategy; empty until one has been run. */
  library?: SavedBacktest[];
  /** Autopilot's status; undefined when this scene didn't ask for it, null
   *  when the read failed (backend down). */
  autopilot?: AutopilotStatus | null;
  /** The forecast scoreboard (local SQLite, no network), for the Council's
   *  real forecasters; undefined when the scene didn't ask for it, null when
   *  the read failed. */
  scoreboard?: ForecastScoreboard | null;
  /** The Council's "Personas | Your agents" toggle; null = not chosen. */
  councilChoice?: 'personas' | 'agents' | null;
}

/** The HUD's numbers, with every one nobody could produce left `null` (drawn
 *  as an em dash). The backend fills an account it has never read with zeros:
 *  a fresh install with no keys reports `winRate: 0`, `sessionPnlUsd: 0` and
 *  `totalUsd: 0`, and a HUD that prints "+$0.00 · 0.0% win rate" over that is
 *  telling the user something about a bot that has never traded. */
export interface HudNumbers {
  pnl: number | null;
  roi: number | null;
  winRate: number | null;
  /** Bot trades settled today (wins + losses). */
  settledToday: number | null;
  open: number | null;
  signals: number | null;
}

function num(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

export function hudNumbers(a: AccountSnapshot | null, s: ScannerStats | null): HudNumbers {
  const pnl = sessionPnlOf(a);
  const wins = num(a?.wins);
  const losses = num(a?.losses);
  const tw = num(a?.todayWins);
  const tl = num(a?.todayLosses);
  return {
    pnl,
    roi: pnl === null ? null : num(a?.sessionRoiPct),
    // A win rate over zero settled trades is not 0%, it's undefined.
    winRate: wins !== null && losses !== null && wins + losses > 0 ? num(a?.winRate) : null,
    settledToday: tw !== null && tl !== null ? tw + tl : null,
    open: num(a?.openCount),
    signals: s ? s.whales.total + s.momentum.total : null,
  };
}

/** The account balance, only when there is one: a zero total with no session
 *  baseline is "never read" (no keys, backend still starting), not "broke". */
export function balanceOf(a: AccountSnapshot | null): number | null {
  if (!a) return null;
  const t = num(a.totalUsd);
  if (t === null) return null;
  if (t > 0) return t;
  return num(a.sessionBaselineUsd) !== null && (a.sessionBaselineUsd as number) > 0 ? t : null;
}
