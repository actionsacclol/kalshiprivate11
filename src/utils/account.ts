import type { AccountMode, BookEnv, TraderConfig } from '@shared/types';

/**
 * The app-wide account mode, read from config.
 *
 * Paper is Kalshi production's real prices with imaginary money; Live is the
 * user's real Kalshi account. Paper is the master: in Paper nothing anywhere
 * in the app can send a real order (python kalshi_api routes every account
 * call to the paper exchange, and signs nothing), so the renderer only needs
 * to SAY which one is in force — it never decides it.
 */

type Cfg = Partial<Pick<TraderConfig, 'accountMode'>> | null | undefined;

/** Live only on the exact word; anything else (missing, loading) is Paper,
 *  the side that cannot spend money. */
export function isLive(c: Cfg): boolean {
  return c?.accountMode === 'live';
}

export function accountModeOf(c: Cfg): AccountMode {
  return isLive(c) ? 'live' : 'paper';
}

/** The ledger scope rows of the current mode carry (`kalshiEnv` on a row). */
export function bookEnvOf(c: Cfg): BookEnv {
  return isLive(c) ? 'production' : 'paper';
}

export const BOOK_LABEL: Record<BookEnv, string> = {
  paper: 'Paper',
  production: 'Live',
  demo: 'Kalshi demo (retired)',
};

export const MODE_LABEL: Record<AccountMode, string> = {
  paper: 'Paper',
  live: 'Live',
};
