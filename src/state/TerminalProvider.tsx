import {
  createContext, ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState,
} from 'react';
import { userMessage } from '../utils/errors';

/**
 * Terminal navigation + watchlist.
 *
 * Deliberately its own context rather than a slice of AppStateProvider: that
 * one re-renders on every account poll, and the market page holds
 * subscriptions and a chart that must not be torn down twice a second.
 *
 * ── The identity trap ────────────────────────────────────────────────────
 * Every callback below is `useCallback`-stable and reads mutable state through
 * a ref, so `openMarket` / `toggleWatch` keep the same identity for the life of
 * the provider. A `useEffect` in a consumer must depend on THOSE, never on the
 * context object — depending on the whole context re-runs the effect on every
 * state change, which tears down and rebuilds the live subscription that was
 * accumulating the data the effect exists to collect. That failure is invisible
 * (React batches the writes into no net change) and it means a live chart can
 * never fill in.
 */
interface TerminalApi {
  /** The market page currently open, or null while Discover is showing. */
  activeTicker: string | null;
  watchlist: string[];
  openMarket: (ticker: string) => void;
  closeMarket: () => void;
  toggleWatch: (ticker: string) => void;
  isWatched: (ticker: string) => boolean;
  refreshWatchlist: () => void;
}

const Ctx = createContext<TerminalApi | null>(null);

export function useTerminal(): TerminalApi {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error('useTerminal must be inside TerminalProvider');
  return ctx;
}

export function TerminalProvider({ children }: { children: ReactNode }) {
  const [activeTicker, setActiveTicker] = useState<string | null>(null);
  const [watchlist, setWatchlist] = useState<string[]>([]);

  // Read through a ref inside the callbacks so their identity never depends on
  // the current value — see the identity trap above.
  const watchRef = useRef<string[]>([]);
  watchRef.current = watchlist;

  const refreshWatchlist = useCallback((): void => {
    void window.krypt.terminal
      .watchlist()
      .then(setWatchlist)
      .catch(() => { /* main owns this; a read failure leaves the last list */ });
  }, []);

  useEffect(() => {
    refreshWatchlist();
  }, [refreshWatchlist]);

  const openMarket = useCallback((ticker: string): void => {
    const t = (ticker || '').trim().toUpperCase();
    if (t) setActiveTicker(t);
  }, []);

  const closeMarket = useCallback((): void => setActiveTicker(null), []);

  const toggleWatch = useCallback((ticker: string): void => {
    const t = (ticker || '').trim().toUpperCase();
    if (!t) return;
    const watched = !watchRef.current.includes(t);
    // Optimistic: main is the source of truth and returns the canonical list,
    // but a star that lags a round trip feels broken.
    setWatchlist((cur) => (watched ? [t, ...cur] : cur.filter((x) => x !== t)));
    void window.krypt.terminal
      .setWatched({ ticker: t, watched })
      .then(setWatchlist)
      .catch(refreshWatchlist);
  }, [refreshWatchlist]);

  const isWatched = useCallback(
    (ticker: string): boolean => watchRef.current.includes((ticker || '').toUpperCase()),
    [],
  );

  const value = useMemo<TerminalApi>(() => ({
    activeTicker, watchlist, openMarket, closeMarket, toggleWatch, isWatched,
    refreshWatchlist,
  }), [activeTicker, watchlist, openMarket, closeMarket, toggleWatch, isWatched, refreshWatchlist]);

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/**
 * Poll something on an interval, with the request in flight guarded so a slow
 * backend cannot stack up calls, and with the loader shown only on the FIRST
 * load — a spinner that reappears every poll makes a live screen unreadable.
 *
 * `deps` should name the entity (a ticker, an interval), never the fetcher, so
 * an inline arrow does not restart the poll on every render.
 */
export function usePoll<T>(
  fetcher: () => Promise<T>,
  intervalMs: number,
  deps: unknown[],
  enabled = true,
): { data: T | null; error: string | null; loading: boolean; reload: () => void } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const fetchRef = useRef(fetcher);
  fetchRef.current = fetcher;

  /**
   * A generation token, not a boolean.
   *
   * Two bugs lived in the boolean version, and they compounded:
   *
   *   * A single `alive` ref was shared by every run of the effect. On a deps
   *     change React runs the cleanup (`alive = false`) and then the new effect
   *     body (`alive = true`) in the same commit, so a request still in flight
   *     for the PREVIOUS ticker sailed through the guard and was committed as
   *     the new one's data. You would open market B and see market A's book.
   *
   *   * An `inFlight` boolean was never cleared by the cleanup, so the new
   *     entity's immediate fetch returned early and you waited a whole poll
   *     interval for the right data — while the wrong data sat on screen.
   *
   * One counter fixes both: every run stamps its generation, any later run
   * supersedes it, and a superseded response is dropped instead of committed.
   */
  const gen = useRef(0);
  // In-flight guard, scoped to a generation. Both halves are needed and each
  // was a bug on its own: without the generation a stale response for the
  // previous entity gets committed; without the guard a backend slower than
  // the poll interval accumulates requests (measured: eleven outstanding
  // fetches in one second at a 100ms interval).
  const inFlight = useRef(-1);

  const run = useCallback(async (mine: number): Promise<void> => {
    if (inFlight.current === mine) return;   // this generation is already busy
    inFlight.current = mine;
    try {
      const v = await fetchRef.current();
      if (mine !== gen.current) return;   // a newer entity already won
      setData(v);
      setError(null);
    } catch (e) {
      if (mine !== gen.current) return;
      // Keep the last good data on screen and label it, rather than blanking
      // the panel — stale-and-said-so beats empty-and-unexplained.
      setError(userMessage(e));
    } finally {
      if (inFlight.current === mine) inFlight.current = -1;
      if (mine === gen.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const mine = ++gen.current;          // supersede anything still in flight
    if (!enabled) {
      setLoading(false);
      return;
    }
    setLoading(true);
    // Entity changed: drop whatever the previous one had, so a stale row can
    // never be read as belonging to the new one while the first fetch lands.
    setData(null);
    void run(mine);
    if (intervalMs <= 0) return;
    const id = setInterval(() => {
      if (mine === gen.current) void run(mine);
    }, intervalMs);
    return () => clearInterval(id);
    // `run` is stable by construction; `deps` names the entity being polled.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [run, intervalMs, enabled, ...deps]);

  const reload = useCallback((): void => { void run(gen.current); }, [run]);
  return { data, error, loading, reload };
}
