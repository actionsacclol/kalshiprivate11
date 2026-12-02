import type { Crypto15mRunner, TraderConfig } from '@shared/types';

/**
 * Which 15m runners would place REAL orders under this config — the same
 * gate the backend's run_tick applies (crypto15m_trader.py), read from config
 * so the app-wide banner can answer without polling the 15m status.
 *
 * The 15m "Real orders (LIVE)" switch is the master: a runner's own `live`
 * can only narrow it, never widen it. Before that rule, a Multi-Run runner
 * set to live traded real money with the master off, and this banner — which
 * read only the master — neither showed it nor could stop it.
 *
 * Returns the live runners, or `null` for the legacy single engine (no
 * roster), which is live exactly when the master is armed. Empty when nothing
 * would place a real order. Does not know whether Kalshi credentials verify:
 * armed-but-disconnected still shows, which is the loud direction to err in.
 */
export function c15RealOrderRunners(
  config: Partial<TraderConfig> | null | undefined,
): Crypto15mRunner[] | null {
  // Paper is the master: in Paper every runner trades the paper simulation,
  // whatever its own mode or the 15m switch say.
  if (!config?.crypto15mEnabled || !config.crypto15mLive || config.accountMode !== 'live') {
    return [];
  }
  const roster = (config.crypto15mRunners ?? []) as Crypto15mRunner[];
  if (roster.length === 0) return null;
  return roster.filter((r) => r.enabled && r.mode === 'live');
}

/** True when some 15m runner would place a real order under this config. */
export function c15PlacesRealOrders(config: Partial<TraderConfig> | null | undefined): boolean {
  const r = c15RealOrderRunners(config);
  return r === null || r.length > 0;
}

/** Runners the user set to live that the master switch is holding back. */
export function c15WaitingLiveRunners(
  config: Partial<TraderConfig> | null | undefined,
): Crypto15mRunner[] {
  if (config?.crypto15mLive) return [];
  return ((config?.crypto15mRunners ?? []) as Crypto15mRunner[])
    .filter((r) => r.enabled && r.mode === 'live');
}
