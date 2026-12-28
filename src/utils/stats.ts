import { fmtNum } from './format';

/**
 * Small counted-or-dash helpers (invariant 1: a value nobody could produce is
 * null, and renders as a dash). Every one of these used to print a number
 * where there was nothing to count: "0.0%" hit rates over zero settled
 * signals, a "0.0%" win rate over zero trades, "0 tok" for a run whose
 * provider reports no usage.
 */

/** Hit rate over SETTLED signals, or a dash when none has settled. */
export function hitRate(s: { resolved: number; winRate: number } | null | undefined): string {
  if (!s || !(s.resolved > 0) || !Number.isFinite(s.winRate)) return '—';
  return `${s.winRate.toFixed(1)}%`;
}

/** The same, with the count beside it while it is small: "100.0%" over two
 *  settled signals read as a track record on the Dashboard. */
export function hitRateCounted(s: { resolved: number; winRate: number } | null | undefined): string {
  const rate = hitRate(s);
  return s && rate !== '—' && s.resolved < 20 ? `${rate} (${s.resolved})` : rate;
}

/** Wins over decided trades, in percent, or null when nothing was decided. */
export function winRatePct(wins: number | null | undefined, losses: number | null | undefined): number | null {
  const w = Number(wins ?? 0);
  const l = Number(losses ?? 0);
  if (!Number.isFinite(w) || !Number.isFinite(l) || w + l <= 0) return null;
  return (w / (w + l)) * 100;
}

/** "1,234 tok", "~1,234 tok (estimated)", or "—" when the run reported none. */
export function fmtTokens(input: number | null | undefined, output: number | null | undefined, estimated?: boolean): string {
  const parts = [input, output].filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
  if (!parts.length) return '—';
  const n = parts.reduce((a, b) => a + b, 0);
  return estimated ? `~${fmtNum(n)} tok (estimated)` : `${fmtNum(n)} tok`;
}
