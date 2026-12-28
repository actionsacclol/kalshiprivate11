import { useEffect, useRef, useState } from 'react';
import { Download, FlaskConical, Play, Square } from 'lucide-react';
import {
  Area, AreaChart, Bar, BarChart, Cell, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from 'recharts';
import type {
  CollectionQuality, CollectionStats, Crypto15mBacktest, PriceHistory, TraderConfig,
} from '@shared/types';
import { BacktestVerdict, edgeTone } from '../components/BacktestVerdict';
import { Card, Page, Switch } from '../components/common';
import { HistoryCard } from '../components/HistoryCard';
import { OrderSpeedCard } from '../components/OrderSpeedCard';
import { RealityCheckCard } from '../components/RealityCheckCard';
import { useApp } from '../state/AppStateProvider';
import { cls, fmtUsd } from '../utils/format';
import { backtestEvent, publishActivity } from '../state/activity';
import { userMessage } from '../utils/errors';

type Engine = 'crypto15m' | 'main';

/** 15m strategy presets replayable WITHOUT touching the live config — the
 * backtest RPC merges these over current settings for the run only. The exit and
 * order style must be set too: the replay simulates them, so the fade (bought
 * near 10¢, no stop) would otherwise be stopped out by a 40¢ default at once. */
const C15_STRATS: { id: string; name: string; patch: Partial<TraderConfig> }[] = [
  { id: 'current', name: 'My current settings', patch: {} },
  {
    id: 'sniper', name: 'Settlement Sniper',
    patch: {
      crypto15mDirectionMode: 'model', crypto15mUseRules: false,
      crypto15mModelMinProb: 0.97, crypto15mModelMinEdgeCents: 2,
      crypto15mModelFinalMinute: true, crypto15mTimeDelayMin: 5, crypto15mEntryMax: 0.97,
      crypto15mEntryStyle: 'taker', crypto15mExitThreshold: 0.4,
    },
  },
  {
    id: 'favorite', name: 'Deep Favorite',
    patch: {
      crypto15mDirectionMode: 'favorite', crypto15mUseRules: false,
      crypto15mEntryThreshold: 0.95, crypto15mEntryMax: 0.98, crypto15mTimeDelayMin: 6,
      crypto15mEntryStyle: 'maker', crypto15mExitThreshold: 0.4,
    },
  },
  {
    id: 'contrarian', name: 'Contrarian fade',
    patch: {
      crypto15mDirectionMode: 'contrarian', crypto15mUseRules: false,
      crypto15mEntryThreshold: 0.90, crypto15mTimeDelayMin: 8,
      crypto15mEntryStyle: 'maker', crypto15mExitThreshold: 0,
    },
  },
];

const WINDOWS = [7, 14, 30, 60];

const pct = (v: number | null) => (v == null ? '—' : `${v < 10 ? v.toFixed(1) : Math.round(v)}%`);

/** How good the recording is, not only how much of it there is. */
function C15Quality({ q }: { q: CollectionQuality }) {
  const since = q.tape.sinceMs == null ? null
    : new Date(q.tape.sinceMs).toLocaleDateString([], { day: 'numeric', month: 'short' });
  return (
    <p className="mt-1 text-xs text-krypt-dim">
      {q.windows === 0
        ? `No market recorded to its end in the last ${q.days} days yet. `
        : `Last ${q.days} days: a price every ${q.medianGapSec == null ? '—' : `${Math.round(q.medianGapSec)}s`}, `
          + `${pct(q.followedPct)} of windows recorded start to finish. `}
      {since
        ? `Exact prices since ${since}${q.tape.bytes == null ? '' : ` (${(q.tape.bytes / 1e6).toFixed(1)} MB)`}.`
        : 'No exact prices recorded yet.'}
      {/* A full recording drops trades first. Without this line it read the same with or without them. */}
      {q.tapeTrades?.fit === false && ' The recording is full and keeps no trades, only prices.'}
      {q.tapeTrades?.fit !== false && q.tapeTrades?.listed
        ? ` Kalshi's list of trades downloaded for ${q.tapeTrades.listed.toLocaleString()} markets.` : ''}
      {q.pendingOverHour > 0 && ` ${q.pendingOverHour} finished windows still wait for a result.`}
    </p>
  );
}

const TRADE_DAYS = [1, 3, 7];

/** Kalshi's list of every trade, for the markets "Price history" downloaded.
 *  The limit and the cost per coin come from the engine, which measured them
 *  (market_history.TRADE_COST_PER_DAY): BTC alone is about 5,000 requests for
 *  one day, so the cost is shown before the click and a week is the most. */
function TradesCard({ patch, base }: { patch: () => Partial<TraderConfig>; base: TraderConfig | null }) {
  const [h, setH] = useState<PriceHistory | null>(null);
  const [n, setN] = useState(1);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  const read = async () => {
    try {
      const r = await window.krypt.crypto15m.priceHistory();
      if (r) setH(r);
      return r;
    } catch {
      return null;      // engine down: the card stays hidden
    }
  };
  useEffect(() => { void read(); }, []);
  const mine = h?.running === true && h.kind === 'trades';
  useEffect(() => {
    if (!mine) return undefined;
    const t = setInterval(() => void read(), 2000);
    return () => clearInterval(t);
  }, [mine]);

  const start = async () => {
    setBusy(true);
    setNote(null);
    try {
      const now = await read();
      if (!now) setNote('The engine is not running.');
      else if (now.running) setNote('Another download is running. Wait for it, or stop it first.');
      else {
        const r = await window.krypt.crypto15m.downloadHistory({ kind: 'trades', sinceDays: n, config: patch() });
        if (r && r.kind !== 'trades') {
          // An app that does not pass this kind on starts the price download
          // instead. Stop it: the user did not ask for that one.
          const stopped = await window.krypt.crypto15m.stopHistory();
          if (stopped) setH(stopped);
          setNote('This version cannot download trades yet.');
        } else if (r) setH(r);
      }
    } catch (e) {
      setNote(userMessage(e));
    } finally {
      setBusy(false);
    }
  };

  const cost = h?.tradeCostPerDay;
  if (!h || !cost) return null;       // an engine that cannot do it shows no button
  const p = patch();
  const picked = 'crypto15mAssets' in p ? p.crypto15mAssets : base?.crypto15mAssets;
  const coins = Object.keys(cost).filter((a) => !Array.isArray(picked) || picked.includes(a));
  const requests = n * coins.reduce((s, a) => s + cost[a][0], 0);
  const mb = Math.round(n * coins.reduce((s, a) => s + cost[a][1], 0));
  const minutes = (requests * (h.tradeSecPerRequest ?? 1)) / 60;
  const held = h.trades;
  return (
    <Card className="mt-4" header={<div className="text-xs text-krypt-muted">Trades of downloaded markets</div>}>
      <div className="flex flex-wrap items-center gap-x-6 gap-y-3">
        <div className="max-w-xl flex-1 text-xs leading-relaxed text-krypt-dim">
          <p>
            Downloads every trade Kalshi lists for the markets downloaded above, for the coins these
            settings trade. One week at most, and BTC is most of the cost.
          </p>
          {coins.length === 0 ? (
            <p className="mt-1">These settings trade no coin.</p>
          ) : (
            <p className="mt-1">
              {minutes < 90
                ? `About ${requests.toLocaleString()} requests and ${mb.toLocaleString()} MB from Kalshi for ${coins.join(', ')}, around ${Math.round(minutes)} minutes. It only fetches what is missing.`
                : `About ${requests.toLocaleString()} requests and ${mb.toLocaleString()} MB from Kalshi for ${coins.join(', ')}, around ${(minutes / 60).toFixed(1)} hours. It only fetches what is missing.`}
            </p>
          )}
          {held && held.markets > 0 && (
            <p className="mt-1">
              {held.from
                ? `${held.markets.toLocaleString()} downloaded markets have their trades, from ${new Date(held.from).toLocaleDateString([], { day: 'numeric', month: 'short' })} on.`
                : `${held.markets.toLocaleString()} downloaded markets have their trades.`}
            </p>
          )}
        </div>
        <Chips
          options={TRADE_DAYS.filter((d) => d <= (h.maxTradeDays ?? 7)).map((d) => [String(d), `${d}d`] as [string, string])}
          value={String(n)}
          onPick={(v) => setN(Number(v))}
        />
        {mine ? (
          <button
            onClick={() => void window.krypt.crypto15m.stopHistory().then((r) => r && setH(r), () => undefined)}
            className="inline-flex items-center gap-2 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-white"
          >
            <Square className="h-3.5 w-3.5" />
            Stop
          </button>
        ) : (
          <button
            onClick={() => void start()}
            disabled={busy || coins.length === 0}
            className="inline-flex items-center gap-2 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-white transition-colors hover:border-krypt-accent/50 disabled:opacity-50"
          >
            <Download className="h-3.5 w-3.5" />
            Download trades
          </button>
        )}
      </div>
      {mine && (
        <p className="mt-2 text-xs text-krypt-dim">
          {h.total
            ? `${h.done.toLocaleString()} of ${h.total.toLocaleString()} markets, ${(h.requests ?? 0).toLocaleString()} requests and ${((h.downloaded ?? 0) / 1e6).toFixed(1)} MB so far.`
            : 'Looking up what is missing…'}
          {' '}It waits while your bot has an order out. You can keep using the app.
        </p>
      )}
      {!h.running && h.message && h.kind === 'trades' && <p className="mt-2 text-xs text-krypt-dim">{h.message}</p>}
      {note && <p role="alert" className="mt-2 text-xs text-krypt-loss">{note}</p>}
    </Card>
  );
}

export function BacktestPage() {
  const [engine, setEngine] = useState<Engine>('crypto15m');
  const [stratSel, setStratSel] = useState('current');
  const [mainSel, setMainSel] = useState('current');
  const [source, setSource] = useState<'recorded' | 'history'>('recorded');
  const [days, setDays] = useState(30);
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState<Crypto15mBacktest | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const { config, state } = useApp();
  const profiles = state?.customProfiles ?? [];
  const [coll, setColl] = useState<CollectionStats | null>(null);
  const [showData, setShowData] = useState(false);

  const loadCollection = async () => {
    try {
      setColl(await window.krypt.trading.collection());
    } catch { /* backend down */ }
  };
  useEffect(() => { void loadCollection(); }, []);

  const toggleC15Collection = async (on: boolean) => {
    await window.krypt.config.update({ crypto15mRecordSignals: on });
    void loadCollection();
  };

  const toggleMainCollection = async (on: boolean) => {
    await window.krypt.config.update({ mainRecordSignals: on });
    void loadCollection();
  };

  const [exporting, setExporting] = useState(false);
  const [withTape, setWithTape] = useState(false);
  const exportData = async () => {
    setExporting(true);
    try {
      await window.krypt.trading.exportData({ tape: withTape });
    } finally {
      setExporting(false);
    }
  };

  const sliceProfile = (cfg: TraderConfig, kind: 'crypto15m' | 'main'): Partial<TraderConfig> => {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(cfg)) {
      const is15m = k.startsWith('crypto15m');
      if ((kind === 'crypto15m') === is15m) out[k] = v;
    }
    // Never let a replayed profile arm anything.
    delete out.enableTrading;
    delete out.crypto15mLive;
    return out as Partial<TraderConfig>;
  };

  // The engine tests such settings with both signals on (replay.replay_main).
  const signalsOff = !!config && !config.tradeWhales && !config.tradeMomentum && !config.tradeConvergence;

  const resolvePatch = (): Partial<TraderConfig> => {
    const sel = engine === 'crypto15m' ? stratSel : mainSel;
    if (sel.startsWith('profile:')) {
      const prof = profiles.find((pr) => pr.id === sel.slice(8));
      return prof ? sliceProfile(prof.config, engine) : {};
    }
    if (engine === 'crypto15m' && sel.startsWith('preset:')) {
      return C15_STRATS.find((st) => st.id === sel.slice(7))?.patch ?? {};
    }
    return {}; // current settings
  };

  /** The name the user picked, for the Agent Hub's backtest chamber. */
  const selLabel = (): string => {
    const sel = engine === 'crypto15m' ? stratSel : mainSel;
    if (sel.startsWith('profile:')) return profiles.find((pr) => pr.id === sel.slice(8))?.name ?? 'a strategy';
    if (sel.startsWith('preset:')) return C15_STRATS.find((st) => st.id === sel.slice(7))?.name ?? 'a starter example';
    return 'current settings';
  };

  // The result is drawn under four other cards, about 1,500 px below the
  // button: two of four first-time users pressed Run and saw nothing happen.
  const resultTop = useRef<HTMLDivElement>(null);
  const showResult = (): void => {
    window.setTimeout(() => resultTop.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' }), 60);
  };

  const run = async () => {
    setBusy(true);
    setErr(null);
    try {
      const patch = resolvePatch();
      const r = engine === 'crypto15m'
        ? await window.krypt.crypto15m.backtest({ sinceDays: days, config: patch, source })
        : await window.krypt.crypto15m.backtestMain({ sinceDays: days, config: patch });
      setRes(r);
      if (r) showResult();
      if (!r) setErr('Engine not running — start the app backend first.');
      publishActivity(() => backtestEvent(engine === 'crypto15m' ? '15m' : 'main', selLabel(), days, r));
    } catch (e: any) {
      setErr(userMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Page
      title="Backtest"
      subtitle="While the bot runs it records every 15m market tick and every whale/momentum signal it sees, with outcomes. Test any strategy against that collected history — the same entry, order and exit rules as live, with Kalshi fees — and see WHEN the profit happens, not just how much."
    >
      <Card header={<div className="text-xs first-letter:uppercase text-krypt-muted">Setup</div>}>
        <div className="flex flex-wrap items-end gap-4">
          <Field label="Engine">
            <Chips
              options={[['crypto15m', '15m Crypto'], ['main', 'Main engine (whales + momentum)']]}
              value={engine}
              onPick={(v) => setEngine(v as Engine)}
            />
          </Field>
          {engine === 'crypto15m' && (
            <Field label="Strategy">
              <select
                value={stratSel}
                onChange={(e) => setStratSel(e.target.value)}
                className="rounded-md border border-krypt-border bg-krypt-surface2 px-2.5 py-1.5 text-xs text-white outline-none focus:border-krypt-accent/60"
              >
                <option value="current">Current settings</option>
                <optgroup label="Starter examples (unproven)">
                  {C15_STRATS.filter((st) => st.id !== 'current').map((st) => (
                    <option key={st.id} value={`preset:${st.id}`}>{st.name}</option>
                  ))}
                </optgroup>
                {profiles.some((pr) => pr.kind === 'crypto15m') && (
                  <optgroup label="My strategies">
                    {profiles.filter((pr) => pr.kind === 'crypto15m').map((pr) => (
                      <option key={pr.id} value={`profile:${pr.id}`}>{pr.name}</option>
                    ))}
                  </optgroup>
                )}
              </select>
            </Field>
          )}
          {engine === 'main' && (
            <Field label="Strategy">
              <select
                value={mainSel}
                onChange={(e) => setMainSel(e.target.value)}
                className="rounded-md border border-krypt-border bg-krypt-surface2 px-2.5 py-1.5 text-xs text-white outline-none focus:border-krypt-accent/60"
              >
                <option value="current">Current settings</option>
                {profiles.some((pr) => pr.kind === 'main') && (
                  <optgroup label="My strategies">
                    {profiles.filter((pr) => pr.kind === 'main').map((pr) => (
                      <option key={pr.id} value={`profile:${pr.id}`}>{pr.name}</option>
                    ))}
                  </optgroup>
                )}
              </select>
            </Field>
          )}
          {engine === 'crypto15m' && (
            <Field label="Prices">
              <Chips
                options={[['recorded', 'My recordings'], ['history', 'Downloaded']]}
                value={source}
                onPick={(v) => setSource(v as 'recorded' | 'history')}
              />
            </Field>
          )}
          <Field label="Window">
            <Chips
              options={WINDOWS.map((d) => [String(d), `${d}d`] as [string, string])}
              value={String(days)}
              onPick={(v) => setDays(Number(v))}
            />
          </Field>
          <button
            onClick={() => void run()}
            disabled={busy}
            className="inline-flex items-center gap-2 rounded-md border border-krypt-accent/40 bg-krypt-accent/10 px-4 py-2 text-xs font-semibold text-krypt-accent transition-colors hover:bg-krypt-accent/20 disabled:opacity-50"
          >
            {busy ? <FlaskConical className="h-3.5 w-3.5 animate-pulse" /> : <Play className="h-3.5 w-3.5" />}
            {busy ? 'Replaying…' : 'Run backtest'}
          </button>
        </div>
        {err && <p className="mt-2 text-xs text-krypt-loss">{err}</p>}
        {engine === 'main' && signalsOff && mainSel === 'current' && (
          <p className="mt-2 text-xs text-krypt-muted" data-testid="bt-signals-off">
            Whale and momentum signals are switched off in your settings, so this test runs with both on to show what the bot would have done.
          </p>
        )}
      </Card>

      <div className="mt-4">
        <Card header={<div className="text-xs first-letter:uppercase text-krypt-muted">Data collection</div>}>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="rounded-lg bg-krypt-surface2/50 p-3">
              <Switch
                checked={config?.crypto15mRecordSignals ?? true}
                onChange={(v) => void toggleC15Collection(v)}
                label="Collect 15m crypto data"
                description="Records every 15-minute market's ticks and outcome while the app is open — no trading, no orders, works with the 15m executor fully off. This is the dataset 15m backtests run on."
              />
              <p className="mt-1.5 text-xs text-krypt-dim">
                {coll ? `${coll.c15.windows.toLocaleString()} windows · ${coll.c15.ticks.toLocaleString()} ticks` : '…'}
                {coll?.c15.lastAt ? ` · last ${coll.c15.lastAt.slice(5, 16)} UTC` : ''}
              </p>
              {coll?.quality && <C15Quality q={coll.quality} />}
            </div>
            <div className="rounded-lg bg-krypt-surface2/50 p-3">
              <Switch
                checked={config?.mainRecordSignals ?? true}
                onChange={(v) => void toggleMainCollection(v)}
                label="Collect whale + momentum signals"
                description="Records whale prints and momentum clusters while the app is open — nothing is bought. Note: if Start Trading is ON, scanning stays on regardless (the engine can't follow signals it never sees)."
              />
              <p className="mt-1.5 text-xs text-krypt-dim">
                {coll ? `${coll.main.whales.toLocaleString()} whale signals · ${coll.main.alerts.toLocaleString()} momentum` : '…'}
                {coll?.main.lastAt ? ` · last ${coll.main.lastAt.slice(5, 16)} UTC` : ''}
              </p>
              {coll?.quality && (coll.quality.whaleTapeSeenPct != null || coll.quality.momentumTapeSeenPct != null) && (
                <p className="mt-1 text-xs text-krypt-dim">
                  Of all trades on Kalshi, the whale scanner saw {pct(coll.quality.whaleTapeSeenPct)} and
                  the momentum scanner {pct(coll.quality.momentumTapeSeenPct)}.
                </p>
              )}
            </div>
          </div>
          <button
            onClick={() => void exportData()}
            disabled={exporting}
            className="mr-2 mt-3 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-krypt-dim transition-colors hover:text-white disabled:opacity-50"
          >
            {exporting ? 'Exporting…' : 'Export CSV (all collected data)'}
          </button>
          <button
            onClick={() => setShowData((v) => !v)}
            className="mt-3 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-krypt-dim transition-colors hover:text-white"
          >
            {showData ? 'Hide collected data' : 'View collected data'}
          </button>
          <label className="ml-3 inline-flex items-center gap-1.5 text-xs text-krypt-dim">
            <input type="checkbox" checked={withTape} onChange={(e) => setWithTape(e.target.checked)} />
            Include exact prices in the export (can be hundreds of MB)
          </label>
          {showData && coll && (
            <div className="mt-3 grid gap-4 lg:grid-cols-2">
              <div>
                <div className="mb-1 text-xs first-letter:uppercase text-krypt-dim">Latest 15m windows</div>
                <table className="w-full text-xs">
                  <thead><tr className="text-left text-krypt-dim">
                    <th className="py-0.5 pr-2 font-normal">Asset</th>
                    <th className="py-0.5 pr-2 font-normal">Closes</th>
                    <th className="py-0.5 pr-2 font-normal">Favorite</th>
                    <th className="py-0.5 font-normal">Result</th>
                  </tr></thead>
                  <tbody>
                    {coll.c15.recent.map((r) => (
                      <tr key={r.ticker} className="border-t border-krypt-border">
                        <td className="py-1 pr-2 font-mono text-white">{r.asset}</td>
                        <td className="py-1 pr-2 text-krypt-dim">{r.close_time?.slice(5, 16)}</td>
                        <td className="py-1 pr-2 text-krypt-dim">
                          {r.favorite ?? '—'}{r.favorite_price != null ? ` @ ${Math.round(r.favorite_price * 100)}¢` : ''}
                        </td>
                        <td className="py-1">
                          {!r.resolved ? <span className="text-krypt-dim">open</span>
                            : r.up_won ? <span className="text-krypt-win">UP won</span>
                              : <span className="text-krypt-loss">DOWN won</span>}
                        </td>
                      </tr>
                    ))}
                    {coll.c15.recent.length === 0 && (
                      <tr><td colSpan={4} className="py-2 text-krypt-dim">Nothing yet — leave the app open with collection on.</td></tr>
                    )}
                  </tbody>
                </table>
              </div>
              <div>
                <div className="mb-1 text-xs first-letter:uppercase text-krypt-dim">Latest whale signals</div>
                <table className="w-full text-xs">
                  <thead><tr className="text-left text-krypt-dim">
                    <th className="py-0.5 pr-2 font-normal">Category</th>
                    <th className="py-0.5 pr-2 font-normal">Side</th>
                    <th className="py-0.5 pr-2 font-normal">Price</th>
                    <th className="py-0.5 pr-2 font-normal">Size</th>
                    <th className="py-0.5 font-normal">Result</th>
                  </tr></thead>
                  <tbody>
                    {coll.main.recent.map((r, i) => (
                      <tr key={`${r.ticker}-${i}`} className="border-t border-krypt-border">
                        <td className="py-1 pr-2 text-white">{r.category}</td>
                        <td className="py-1 pr-2 font-mono text-krypt-dim">{r.taker_side}</td>
                        <td className="py-1 pr-2 text-krypt-dim">{Math.round((r.price ?? 0) * 100)}¢</td>
                        <td className="py-1 pr-2 text-krypt-dim">${Math.round(r.dollar_value ?? 0).toLocaleString()}</td>
                        <td className="py-1">
                          {!r.resolved ? <span className="text-krypt-dim">open</span>
                            : r.outcome_correct == null ? <span className="text-krypt-dim">split</span>
                              : r.outcome_correct ? <span className="text-krypt-win">won</span>
                                : <span className="text-krypt-loss">lost</span>}
                        </td>
                      </tr>
                    ))}
                    {coll.main.recent.length === 0 && (
                      <tr><td colSpan={5} className="py-2 text-krypt-dim">Nothing yet — signals record while the app is open.</td></tr>
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </Card>
      </div>

      <HistoryCard
        kind={engine === 'crypto15m' ? 'markets' : 'moments'}
        days={days}
        config={resolvePatch}
        onDone={() => engine === 'crypto15m' && setSource('history')}
      />
      {engine === 'crypto15m' && <TradesCard patch={resolvePatch} base={config} />}
      {engine === 'crypto15m' && <OrderSpeedCard live={config?.accountMode === 'live'} />}
      {engine === 'crypto15m' && <RealityCheckCard days={days} />}

      <div ref={resultTop} className="scroll-mt-4" />
      {res && res.windowsScanned === 0 && engine === 'crypto15m' && source === 'history' && (
        <p className="mt-4 text-xs text-krypt-dim">Nothing is downloaded for these days yet. Use Download above first.</p>
      )}
      {res && res.windowsScanned === 0 && !(engine === 'crypto15m' && source === 'history') && (
        <Card className="mt-4">
          <div className="py-4 text-center">
            <div className="text-sm font-semibold text-white">No collected data yet</div>
            <p className="mx-auto mt-1 max-w-md text-xs leading-relaxed text-krypt-dim">
              This backtest runs on history YOUR bot collects while it runs. Leave the app open
              (monitor mode is enough — no live trading needed) and it records every
              {engine === 'crypto15m'
                ? ' 15-minute market with its outcome. Make sure the 15m Crypto toggle is on (Paper is fine: the markets and prices are the real ones).'
                : ' whale and momentum signal it sees, with outcomes. Data starts accruing immediately.'}
              {' '}Check back after a few hours; the charts get sharper every day it runs.
            </p>
          </div>
        </Card>
      )}
      {res && res.windowsScanned > 0 && res.n === 0 && (
        <Card className="mt-4">
          {res.verdict?.id === 'cannot-judge' ? (
            // This data cannot test these settings at all: looser gates would not help.
            <>
              <div className="text-xs font-semibold text-krypt-warn">
                0 trades over {res.windowsScanned.toLocaleString()} {engine === 'crypto15m' ? 'windows' : 'bars'} scanned.
              </div>
              <BacktestVerdict res={res} />
            </>
          ) : (
            <div className="text-xs leading-relaxed text-krypt-muted">
              <span className="font-semibold text-krypt-warn">
                0 trades over {res.windowsScanned.toLocaleString()} {engine === 'crypto15m' ? 'windows' : 'bars'} scanned.
              </span>{' '}
              No entries triggered in this window — loosen the entry gates or widen the date range.
            </div>
          )}
        </Card>
      )}
      {res && res.windowsScanned > 0 && (
        <>
          <div className="mt-4 grid grid-cols-2 gap-2 text-xs sm:grid-cols-6">
            <Stat label="Trades" value={`${res.n}`} sub={`${res.windowsScanned} ${engine === 'crypto15m' ? 'windows' : 'signals'} scanned`} />
            <Stat label="Win rate" value={res.winRate != null ? `${(res.winRate * 100).toFixed(1)}%` : '—'} />
            <Stat label="Edge / contract" value={res.netEvCentsPerContract != null ? `${res.netEvCentsPerContract.toFixed(2)}¢` : '—'} tone={edgeTone(res)} />
            {/* The total is the edge times the contracts: green or red on the same evidence only. */}
            <Stat label="Total P&L" value={res.n ? fmtUsd(res.totalPnlUsd, { sign: true }) : '—'} tone={edgeTone(res)} />
            <Stat label="Max drawdown" value={res.n ? fmtUsd(res.maxDrawdownUsd) : '—'} tone={res.maxDrawdownUsd < 0 ? 'bad' : undefined} />
            <Stat label="Days traded" value={res.n ? `${res.byDay.length}` : '—'} />
          </div>
          {res.n > 0 && <BacktestVerdict res={res} />}

          <div className="mt-4 grid gap-4 lg:grid-cols-2">
            <Card header={<ChartHead title="Equity over time" hint="Cumulative P&L in trade order — a healthy strategy climbs steadily; one big lucky step means one event carried it." />}>
              <div className="h-48">
                <ResponsiveContainer>
                  <AreaChart data={res.equity.map((e, i) => ({ i, at: e.at ? e.at.slice(5, 16) : String(i), value: e.value }))}>
                    <XAxis dataKey="at" tick={{ fontSize: 9 }} minTickGap={40} stroke="#555" />
                    <YAxis tick={{ fontSize: 9 }} width={40} stroke="#555" />
                    <Tooltip labelStyle={{ color: '#A0A4AB' }} itemStyle={{ color: '#FFFFFF' }} contentStyle={{ background: '#111', border: '1px solid #333', fontSize: 11 }} formatter={(v: number) => fmtUsd(v, { sign: true })} />
                    <Area dataKey="value" stroke="#a78bfa" fill="#a78bfa22" strokeWidth={1.5} />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            </Card>

            <Card header={<ChartHead title="P&L by hour of day (UTC)" hint="The 'first 12 hours print, last 12 lose' check — green bars earn, red bars bleed. Thin bars (low n) are noise, not signal." />}>
              <div className="h-48">
                <ResponsiveContainer>
                  <BarChart data={res.byHourUtc}>
                    <XAxis dataKey="hour" tick={{ fontSize: 9 }} stroke="#555" />
                    <YAxis tick={{ fontSize: 9 }} width={40} stroke="#555" />
                    <Tooltip
                      labelStyle={{ color: '#A0A4AB' }} itemStyle={{ color: '#FFFFFF' }} contentStyle={{ background: '#111', border: '1px solid #333', fontSize: 11 }}
                      formatter={(v: number, _n, item: any) => [`${fmtUsd(v, { sign: true })} (${item?.payload?.wins}/${item?.payload?.n})`, 'P&L']}
                    />
                    <Bar dataKey="pnlUsd">
                      {res.byHourUtc.map((b) => (
                        <Cell key={b.hour} fill={b.pnlUsd >= 0 ? '#34d399' : '#f87171'} />
                      ))}
                    </Bar>
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </Card>
          </div>

          <div className="mt-4">
            <Card header={<ChartHead title="P&L by day" hint="The 'prints one day, sucks the next' check — consistency across days matters more than the total." />}>
              <div className="h-40">
                <ResponsiveContainer>
                  <BarChart data={res.byDay.map((d) => ({ ...d, label: d.day.slice(5) }))}>
                    <XAxis dataKey="label" tick={{ fontSize: 9 }} stroke="#555" />
                    <YAxis tick={{ fontSize: 9 }} width={40} stroke="#555" />
                    <Tooltip
                      labelStyle={{ color: '#A0A4AB' }} itemStyle={{ color: '#FFFFFF' }} contentStyle={{ background: '#111', border: '1px solid #333', fontSize: 11 }}
                      formatter={(v: number, _n, item: any) => [`${fmtUsd(v, { sign: true })} (${item?.payload?.wins}/${item?.payload?.n})`, 'P&L']}
                    />
                    <Bar dataKey="pnlUsd">
                      {res.byDay.map((d) => (
                        <Cell key={d.day} fill={d.pnlUsd >= 0 ? '#34d399' : '#f87171'} />
                      ))}
                    </Bar>
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </Card>
          </div>

          {Object.keys(res.byAsset).length > 0 && (
            <div className="mt-3 flex flex-wrap gap-1.5">
              {Object.entries(res.byAsset).map(([a, st]) => (
                <span key={a} className="rounded bg-krypt-surface2 px-1.5 py-0.5 font-mono text-xs text-krypt-dim">
                  {/* No colour: one coin's total has no evidence test of its own. */}
                  {a} {st.wins}/{st.n} <span className="text-white">{fmtUsd(st.pnlUsd, { sign: true })}</span>
                </span>
              ))}
            </div>
          )}

          <ul className="mt-3 space-y-0.5">
            {res.caveats.map((c, i) => (
              <li key={i} className="text-xs leading-relaxed text-krypt-warn/80">⚠ {c}</li>
            ))}
          </ul>
        </>
      )}
    </Page>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="mb-1 text-xs first-letter:uppercase text-krypt-dim">{label}</div>
      {children}
    </div>
  );
}

function Chips({ options, value, onPick }: {
  options: [string, string][]; value: string; onPick: (v: string) => void;
}) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {options.map(([v, label]) => (
        <button
          key={v}
          onClick={() => onPick(v)}
          className={cls(
            'rounded-md border px-2.5 py-1 text-xs transition-colors',
            v === value
              ? 'border-krypt-accent/60 bg-krypt-accent/15 text-krypt-accent'
              : 'border-krypt-border bg-krypt-surface2 text-krypt-dim hover:text-white',
          )}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

function Stat({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: 'good' | 'bad' }) {
  return (
    <div className="rounded-lg bg-krypt-surface2/60 p-2">
      <div className="text-xs first-letter:uppercase text-krypt-dim">{label}</div>
      <div className={cls('font-mono text-sm', tone === 'good' ? 'text-krypt-win' : tone === 'bad' ? 'text-krypt-loss' : 'text-white')}>{value}</div>
      {sub && <div className="text-xs text-krypt-dim">{sub}</div>}
    </div>
  );
}

function ChartHead({ title, hint }: { title: string; hint: string }) {
  return (
    <div>
      <div className="text-xs first-letter:uppercase text-krypt-muted">{title}</div>
      <div className="mt-0.5 text-xs normal-case tracking-normal text-krypt-dim">{hint}</div>
    </div>
  );
}
