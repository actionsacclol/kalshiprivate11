/**
 * What the tray's trading item does. Kept apart from tray.ts (which imports
 * electron) so the rule is tested.
 *
 * Pausing is always one click: it can only stop orders. Resuming is not, in
 * Live. The top bar asks "Start auto-trading LIVE? … REAL-money orders"
 * before arming the bot, and the tray used to arm it with no question at all
 * — from a menu that does not even say which mode the app is in. In Live the
 * item now opens the window on the Dashboard, where the Start button (and
 * its confirm) is.
 */
export type TrayTradingAction = 'pause' | 'resume' | 'open';

export function trayTradingAction(trading: boolean, live: boolean): TrayTradingAction {
  if (trading) return 'pause';
  return live ? 'open' : 'resume';
}

export function trayTradingLabel(trading: boolean, live: boolean): string {
  const a = trayTradingAction(trading, live);
  if (a === 'pause') return live ? 'Pause Trading (Live)' : 'Pause Trading (Paper)';
  if (a === 'open') return 'Resume Live Trading… (opens the app)';
  return 'Resume Trading (Paper)';
}

/** The once-only notice shown the first time the window's X hides the app. */
export const TRAY_HINT = {
  title: 'Krypt Trader is still running',
  body: 'Closing the window keeps the app (and any trading you switched on) running in the tray. '
    + 'To stop it completely, right-click the tray icon → Quit, or use Quit in the app\'s title bar.',
};
