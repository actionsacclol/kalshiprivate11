import type { AccountSnapshot, TraderConfig } from '@shared/types';
import { accountModeOf, isLive } from './account';

/**
 * The balance, and every number computed from it, or null where nobody knows.
 *
 * QA found an upgraded profile with no key showing "All-time P&L −$1.18":
 * the backend had no balance to read, reported $0.00 cash, and the Dashboard
 * subtracted a stored baseline from that zero. The same happened for a few
 * seconds on every launch, while main answered with a snapshot of zeros.
 * Each was a confident number a user could read as money lost.
 *
 * A balance is UNKNOWN when:
 *  - there is no snapshot (main returns null while the backend is down);
 *  - the backend says so (`balanceKnown: false`);
 *  - the snapshot is for the other book (just switched Paper ↔ Live, and the
 *    first snapshot of the new book has not landed);
 *  - in Live, the key is missing or did not authenticate (no signed read can
 *    have produced it);
 *  - the total itself is not a finite number.
 *
 * Unknown renders as a dash (invariant 1), and every P&L that is a balance
 * delta — session, today, all-time, ROI — is unknown with it. Never "$0.00".
 */
export interface BalanceContext {
  config: Pick<TraderConfig, 'accountMode'> | Partial<TraderConfig> | null | undefined;
  authOk: boolean;
  /** A Kalshi key is saved (null = not known yet). */
  hasKeys: boolean | null;
  /** The engine is up. A snapshot kept from before it stopped is the last
   *  thing it said, not the balance now. Omitted = not known (assume up). */
  engineRunning?: boolean;
}

export interface BalanceView {
  known: boolean;
  totalUsd: number | null;
  cashUsd: number | null;
  portfolioUsd: number | null;
  sessionPnlUsd: number | null;
  sessionRoiPct: number | null;
  alltimePnlUsd: number | null;
  todayPnlUsd: number | null;
  roiPct: number | null;
  /** Why it is unknown, in words, or null when known. */
  why: string | null;
}

const fin = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null);

export function balanceUnknownReason(a: AccountSnapshot | null | undefined, ctx: BalanceContext): string | null {
  if (!a) return 'No balance yet: the trading engine is starting or stopped.';
  if (ctx.engineRunning === false) return 'The trading engine is not running, so there is no current balance.';
  if (a.balanceKnown === false) return 'No balance read yet.';
  if (a.accountMode && a.accountMode !== accountModeOf(ctx.config)) {
    return 'Switching books: the new balance is on its way.';
  }
  if (isLive(ctx.config)) {
    if (ctx.hasKeys === false) return 'No Kalshi key saved, so there is no Live balance to show.';
    if (!ctx.authOk) return 'Kalshi has not accepted the saved key, so the Live balance is unknown.';
  }
  if (fin(a.totalUsd) === null) return 'No balance read yet.';
  return null;
}

export function balanceView(a: AccountSnapshot | null | undefined, ctx: BalanceContext): BalanceView {
  const why = balanceUnknownReason(a, ctx);
  if (why || !a) {
    return {
      known: false, totalUsd: null, cashUsd: null, portfolioUsd: null, sessionPnlUsd: null,
      sessionRoiPct: null, alltimePnlUsd: null, todayPnlUsd: null, roiPct: null, why,
    };
  }
  // Deltas need a baseline too: a P&L against "no baseline yet" is not 0.
  const session = fin(a.sessionBaselineUsd) && (a.sessionBaselineUsd ?? 0) > 0 ? fin(a.sessionPnlUsd) : null;
  const alltime = fin(a.alltimeBaselineUsd) !== null ? fin(a.alltimePnlUsd) : null;
  const today = fin(a.todayBaselineUsd) !== null ? fin(a.todayPnlUsd) : null;
  return {
    known: true,
    totalUsd: fin(a.totalUsd),
    cashUsd: fin(a.cashUsd),
    portfolioUsd: fin(a.portfolioUsd),
    sessionPnlUsd: session,
    sessionRoiPct: session === null ? null : fin(a.sessionRoiPct),
    alltimePnlUsd: alltime,
    todayPnlUsd: today,
    roiPct: (fin(a.startBankrollUsd) ?? 0) > 0 ? fin(a.roiPct) : null,
    why: null,
  };
}
