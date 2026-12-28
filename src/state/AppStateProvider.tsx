import {
  createContext, ReactNode, useContext, useEffect, useMemo, useRef, useState,
} from 'react';
import type {
  AccountSnapshot, AppState, BackendInfo, BotPosition, CredentialsState,
  CredentialsStatusAll,
  LogEntry, ScannerStats, SignalRow, TraderConfig,
} from '@shared/types';

interface AppStateApi {
  state: AppState | null;
  config: TraderConfig | null;
  backend: BackendInfo;
  account: AccountSnapshot | null;
  scannerStats: ScannerStats | null;
  positions: BotPosition[];
  signals: SignalRow[];
  credentials: CredentialsState | null;
  credentialsAll: CredentialsStatusAll | null;
  appVersion: string;
  refresh: {
    state: () => Promise<void>;
    account: () => Promise<void>;
    positions: () => Promise<void>;
    signals: () => Promise<void>;
    scannerStats: () => Promise<void>;
    credentials: () => Promise<void>;
    backend: () => Promise<void>;
  };
}

const AppCtx = createContext<AppStateApi | null>(null);

export function useApp(): AppStateApi {
  const ctx = useContext(AppCtx);
  if (!ctx) throw new Error('useApp must be inside AppStateProvider');
  return ctx;
}

// Logs stream frequently; keeping them in their own context means a new log line
// only re-renders log consumers (the log list on Privacy & logs), not the whole app via useApp().
const LogsCtx = createContext<LogEntry[]>([]);

export function useLogs(): LogEntry[] {
  return useContext(LogsCtx);
}

const DEFAULT_BACKEND: BackendInfo = {
  status: 'stopped',
  pid: null,
  startedAt: null,
  lastError: null,
  pythonOk: false,
  authOk: false,
};

/** OS-level toast for money moments (fills, settlements). Electron grants
 * Notification permission by default; failures are silently ignored. */
function notify(title: string, body: string): void {
  try {
    // eslint-disable-next-line no-new
    new Notification(title, { body, silent: true });
  } catch { /* headless / permission denied — never break state flow */ }
}

export function AppStateProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AppState | null>(null);
  const [backend, setBackend] = useState<BackendInfo>(DEFAULT_BACKEND);
  const [account, setAccount] = useState<AccountSnapshot | null>(null);
  const [scannerStats, setScannerStats] = useState<ScannerStats | null>(null);
  const [positions, setPositions] = useState<BotPosition[]>([]);
  const [signals, setSignals] = useState<SignalRow[]>([]);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [credentials, setCredentials] = useState<CredentialsState | null>(null);
  const [credentialsAll, setCredentialsAll] = useState<CredentialsStatusAll | null>(null);
  // Empty until main answers: a hardcoded fallback version ("3.0.0") was
  // shown on every launch of a 6.x build until it did.
  const [appVersion, setAppVersion] = useState('');

  const positionsByIdRef = useRef<Map<number, BotPosition>>(new Map());
  const signalsByKeyRef = useRef<Map<string, SignalRow>>(new Map());

  const flushPositions = (): void => {
    const arr = Array.from(positionsByIdRef.current.values());
    const ts = (p: BotPosition): number => {
      for (const c of [p.lastUpdated, p.resolvedAt, p.createdAt]) {
        if (!c) continue;
        const t = new Date(c).getTime();
        if (Number.isFinite(t)) return t;
      }
      return 0;
    };
    arr.sort((a, b) => ts(b) - ts(a));
    setPositions(arr.slice(0, 500));
  };

  const flushSignals = (): void => {
    const arr = Array.from(signalsByKeyRef.current.values());
    arr.sort((a, b) => {
      const ta = new Date(a.createdAt).getTime();
      const tb = new Date(b.createdAt).getTime();
      return (Number.isFinite(tb) ? tb : 0) - (Number.isFinite(ta) ? ta : 0);
    });
    setSignals(arr.slice(0, 300));
  };

  const refreshState = async (): Promise<void> => {
    try {
      const s = await window.krypt.state.get();
      setState(s);
    } catch {   }
  };

  const refreshAccount = async (): Promise<void> => {
    try {
      const a = await window.krypt.data.account();
      setAccount(a);
    } catch {   }
  };

  // Every book ('all'): History and Positions pick a book client-side, and
  // the backend's default is now the current book only.
  const refreshPositions = async (): Promise<void> => {
    try {
      const rows = await window.krypt.data.positions({ limit: 500, env: 'all' });
      const map = new Map<number, BotPosition>();
      for (const r of rows) map.set(r.id, r);
      positionsByIdRef.current = map;
      flushPositions();
    } catch {   }
  };

  const refreshSignals = async (): Promise<void> => {
    try {
      const rows = await window.krypt.data.signals({ limit: 300 });
      const map = new Map<string, SignalRow>();
      for (const r of rows) map.set(`${r.source}:${r.id}`, r);
      signalsByKeyRef.current = map;
      flushSignals();
    } catch {   }
  };

  const refreshScannerStats = async (): Promise<void> => {
    try {
      const s = await window.krypt.data.scannerStats();
      setScannerStats(s);
    } catch {   }
  };

  const refreshCredentials = async (): Promise<void> => {
    try {
      const [c, all] = await Promise.all([
        window.krypt.credentials.status(),
        window.krypt.credentials.statusAll().catch(() => null),
      ]);
      setCredentials(c);
      setCredentialsAll(all);
    } catch {   }
  };

  const refreshBackend = async (): Promise<void> => {
    try {
      const b = await window.krypt.backend.info();
      setBackend(b);
    } catch {   }
  };

  useEffect(() => {
    let mounted = true;
    const init = async () => {
      // App state on its own, first: it alone decides whether onboarding
      // shows. This used to be one Promise.all with eight other reads, so a
      // single one rejecting (the backend still starting, a scanner query
      // throwing) dropped ALL of them — state included — and a first-run
      // user got no onboarding and no disclaimer at all.
      try {
        const s = await window.krypt.state.get();
        if (mounted) setState(s);
      } catch { /* state:changed will deliver it */ }
      const [b, a, c, ss, pos, sig, ls, ver] = await Promise.allSettled([
        window.krypt.backend.info(),
        window.krypt.data.account(),
        window.krypt.credentials.status(),
        window.krypt.data.scannerStats(),
        window.krypt.data.positions({ limit: 500, env: 'all' }),
        window.krypt.data.signals({ limit: 300 }),
        window.krypt.logs.tail(500),
        window.krypt.app.version(),
      ]);
      if (!mounted) return;
      if (b.status === 'fulfilled') setBackend(b.value);
      if (a.status === 'fulfilled') setAccount(a.value);
      if (c.status === 'fulfilled') setCredentials(c.value);
      void window.krypt.credentials.statusAll().then(setCredentialsAll).catch(() => null);
      if (ss.status === 'fulfilled') setScannerStats(ss.value);
      if (pos.status === 'fulfilled') {
        const pmap = new Map<number, BotPosition>();
        for (const r of pos.value) pmap.set(r.id, r);
        positionsByIdRef.current = pmap;
        flushPositions();
      }
      if (sig.status === 'fulfilled') {
        const smap = new Map<string, SignalRow>();
        for (const r of sig.value) smap.set(`${r.source}:${r.id}`, r);
        signalsByKeyRef.current = smap;
        flushSignals();
      }
      if (ls.status === 'fulfilled') setLogs(ls.value);
      if (ver.status === 'fulfilled') setAppVersion(ver.value);
    };
    void init();

    const offState = window.krypt.state.onChange((s) => setState(s));
    const offBackend = window.krypt.backend.onInfo((b) => setBackend(b));
    const offAccount = window.krypt.data.onAccount((a) => setAccount(a));
    const offPos = window.krypt.data.onPosition((p) => {
      // Money-moment notifications: diff status transitions so fills,
      // stop-outs and settlements surface without staring at a table.
      const prev = positionsByIdRef.current.get(p.id);
      if (prev && prev.status !== p.status) {
        const name = p.title || p.ticker;
        if (p.status === 'filled' && prev.status !== 'filled') {
          notify(`Filled: ${name}`, `${p.filledContracts} @ ${p.avgFillPriceCents ?? '?'}¢`);
        } else if (p.resolved && !prev.resolved && typeof p.pnlUsd === 'number') {
          const won = p.pnlUsd >= 0;
          notify(`${won ? 'Won' : 'Lost'} $${Math.abs(p.pnlUsd).toFixed(2)} — ${name}`, p.status ?? '');
        }
      }
      positionsByIdRef.current.set(p.id, p);
      flushPositions();
    });
    const offSig = window.krypt.data.onSignal((s) => {
      signalsByKeyRef.current.set(`${s.source}:${s.id}`, s);
      flushSignals();
    });
    const offLog = window.krypt.logs.onAppend((entry) => {
      setLogs((cur) => {
        const next = [...cur, entry];
        if (next.length > 1000) next.splice(0, next.length - 1000);
        return next;
      });
    });
    const offCreds = window.krypt.credentials.onChanged(() => {
      void refreshCredentials();
    });
    const offReset = window.krypt.app.onDataReset(() => {
      positionsByIdRef.current = new Map();
      signalsByKeyRef.current = new Map();
      setPositions([]);
      setSignals([]);
      void Promise.all([
        refreshAccount(),
        refreshPositions(),
        refreshSignals(),
        refreshScannerStats(),
      ]);
    });

    const intervals: number[] = [];
    intervals.push(window.setInterval(() => void refreshCredentials(), 6000));
    intervals.push(window.setInterval(() => void refreshScannerStats(), 8000));
    intervals.push(window.setInterval(() => void refreshSignals(), 12000));
    intervals.push(window.setInterval(() => void refreshPositions(), 12000));

    return () => {
      mounted = false;
      offState();
      offBackend();
      offAccount();
      offPos();
      offSig();
      offLog();
      offCreds();
      offReset();
      for (const i of intervals) window.clearInterval(i);
    };
  }, []);

  const config = state?.config ?? null;

  // Paper ↔ Live is a different book. Re-read the balance and the book at
  // once instead of showing the previous one's numbers under the new label
  // until the next push or poll; the stale snapshot is dropped first, so the
  // gap reads as a dash (utils/balance.ts), never as the other book's money.
  const accountMode = config?.accountMode;
  const firstMode = useRef(true);
  useEffect(() => {
    if (accountMode === undefined) return;
    if (firstMode.current) { firstMode.current = false; return; }
    setAccount(null);
    void refreshAccount();
    void refreshPositions();
    void refreshSignals();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accountMode]);

  const api = useMemo<AppStateApi>(
    () => ({
      state,
      config,
      backend,
      account,
      scannerStats,
      positions,
      signals,
      credentials,
      credentialsAll,
      appVersion,
      refresh: {
        state: refreshState,
        account: refreshAccount,
        positions: refreshPositions,
        signals: refreshSignals,
        scannerStats: refreshScannerStats,
        credentials: refreshCredentials,
        backend: refreshBackend,
      },
    }),
    [
      state, config, backend, account, scannerStats, positions, signals,
      credentials, credentialsAll, appVersion,
    ],
  );

  return (
    <AppCtx.Provider value={api}>
      <LogsCtx.Provider value={logs}>{children}</LogsCtx.Provider>
    </AppCtx.Provider>
  );
}
