import { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, Search, ShieldAlert, Tractor } from 'lucide-react';
import type {
  PerpsMarketRow, PerpsMarketsView, PerpsRiskView, PerpsStatus, PerpsWallet,
} from '@shared/types';
import { Card, Page, Switch } from '../components/common';
import { useApp } from '../state/AppStateProvider';
import { isWindowVisible } from '../state/visibility';
import { isLive } from '../utils/account';
import { cls, fmtUsd } from '../utils/format';

/** Market list refresh. The backend caches 15 s, so a faster poll would only
 *  re-read its cache; slower keeps a 143-row table from flickering. */
const MARKETS_POLL_MS = 15_000;
const RISK_POLL_MS = 10_000;

/** Perpetual futures — Kalshi's margin API.
 *
 * Only the volume FARMER lives here. The research program (passive recorder +
 * rule-builder strategy engine) was removed 2026-07-16: an 11-strategy audit
 * on real recorded data found zero profitable configurations, and every
 * standing re-check trigger (fee cut, funding regime, stale quotes) came back
 * cold. The farmer survives because it has a real, honest job: Kalshi pays a
 * one-time signup reward for trading $50 of perps volume, and the farmer
 * generates that volume as cheaply as possible (maker-only, loss-capped) —
 * then auto-halts the moment farming costs more than it returns.
 */
export function PerpsPage() {
  const { config } = useApp();
  const live = isLive(config);
  const [st, setSt] = useState<PerpsStatus | null>(null);

  const load = async () => {
    try {
      setSt(await window.krypt.perps.status());
    } catch { /* backend down */ }
  };

  useEffect(() => {
    void load();
    const t = setInterval(() => void load(), 3000);
    return () => clearInterval(t);
  }, []);

  return (
    <Page
      title="Perpetuals"
      subtitle="Kalshi perpetual futures. One tool lives here: a maker-only volume farmer for claiming Kalshi's one-time perps signup reward at minimal cost. It is a volume engine with a loss budget — not a profit strategy."
    >
      <div className="mb-4 rounded-lg border border-krypt-loss/40 bg-krypt-loss/5 p-3">
        <div className="flex items-start gap-2">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-krypt-loss" />
          <div className="text-[11px] leading-relaxed text-krypt-muted">
            <span className="font-semibold text-krypt-loss">Perpetual futures are leveraged derivatives and can lose more than you put in.</span>{' '}
            We audited 11 perps trading strategies on real recorded Kalshi data (adversarially
            verified) and found <span className="font-semibold text-white">zero profitable configurations</span> —
            the books are professionally index-pegged and the fees exceed every edge we could measure.
            That's why there is no strategy panel here. The farmer below exists for exactly one
            positive-EV action: Kalshi's one-time signup reward for trading $50 of volume, which the
            farmer earns for a few cents in maker fees. Farming beyond that loses money and the
            farmer will halt itself. Nothing here is financial advice.
          </div>
        </div>
      </div>

      {!live && (
        <div className="mb-4 rounded-lg border border-krypt-purple/30 bg-krypt-purple/5 p-3 text-[11px] leading-relaxed text-krypt-muted" data-testid="perps-paper-note">
          <span className="font-semibold text-white">You're in Paper.</span> The market list below is
          real — Kalshi's public perps data, the same in both modes. The perps wallet, the farmer and
          positions need Live: Paper has no perps book, so nothing here can trade or show a balance.
        </div>
      )}

      <div className="mb-4">
        <MarketsCard />
      </div>

      <div className="mb-4">
        <RiskCard live={live} />
      </div>

      <div className="mb-4">
        <WalletCard w={st?.wallet ?? null} live={live} />
      </div>

      <FarmerCard st={st} onChanged={() => void load()} />
    </Page>
  );
}

function FarmerCard({ st, onChanged }: { st: PerpsStatus | null; onChanged: () => void }) {
  const { config } = useApp();
  const f = st?.farmer;
  const [flattening, setFlattening] = useState(false);

  const toggle = async (on: boolean) => {
    await window.krypt.config.update({ perpsFarmEnabled: on });
    onChanged();
  };

  const flatten = async () => {
    setFlattening(true);
    try {
      await window.krypt.perps.farmFlatten();
      onChanged();
    } finally {
      setFlattening(false);
    }
  };

  const setNum = (key: 'perpsFarmClipContracts' | 'perpsFarmMaxInventoryContracts' | 'perpsFarmDailyLossUsd' | 'perpsFarmDailyVolumeUsd' | 'perpsFarmLifetimeVolumeUsd' | 'perpsFarmMaxFeeBps') =>
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const v = Number(e.target.value);
      if (Number.isFinite(v)) void window.krypt.config.update({ [key]: v });
    };

  return (
    <Card header={
      <div className="flex items-center gap-2">
        <Tractor className="h-3.5 w-3.5 text-krypt-purple" />
        <div className="text-xs uppercase tracking-wider text-krypt-muted">Volume farmer</div>
        {f?.halted && (
          <span className="rounded-full border border-krypt-warn/40 bg-krypt-warn/10 px-2 py-0.5 text-[10px] uppercase tracking-wider text-krypt-warn">
            halted today
          </span>
        )}
      </div>
    }>
      <div className="grid gap-4 lg:grid-cols-2">
        <div>
          <Switch
            checked={config?.perpsFarmEnabled ?? false}
            onChange={(v) => void toggle(v)}
            label="Farm perps volume (maker-only)"
            description="Rests one small buy and one small sell at the best bid/ask and lets the market trade through them — real two-sided liquidity, never taker, never self-matching. Use it to earn Kalshi's one-time perps signup reward (trade $50 of volume) for a few cents in maker fees, then turn it off. Auto-halts for the day if the measured cost per $ of volume exceeds the cap, or at the daily loss cap. Needs funds in the perps wallet."
          />
          <div className="mt-3 grid grid-cols-2 gap-2">
            <label className="text-[11px] text-krypt-dim">
              Clip (contracts)
              <input type="number" min={1} max={100} defaultValue={config?.perpsFarmClipContracts ?? 1}
                onBlur={setNum('perpsFarmClipContracts')}
                className="mt-1 w-full rounded-md border border-krypt-border bg-krypt-surface2 px-2 py-1 text-xs text-white outline-none focus:border-krypt-purple/60" />
            </label>
            <label className="text-[11px] text-krypt-dim">
              Max inventory (contracts)
              <input type="number" min={1} max={1000} defaultValue={config?.perpsFarmMaxInventoryContracts ?? 3}
                onBlur={setNum('perpsFarmMaxInventoryContracts')}
                className="mt-1 w-full rounded-md border border-krypt-border bg-krypt-surface2 px-2 py-1 text-xs text-white outline-none focus:border-krypt-purple/60" />
            </label>
            <label className="text-[11px] text-krypt-dim">
              Daily loss cap ($)
              <input type="number" min={0.1} step={0.5} defaultValue={config?.perpsFarmDailyLossUsd ?? 2}
                onBlur={setNum('perpsFarmDailyLossUsd')}
                className="mt-1 w-full rounded-md border border-krypt-border bg-krypt-surface2 px-2 py-1 text-xs text-white outline-none focus:border-krypt-purple/60" />
            </label>
            <label className="text-[11px] text-krypt-dim">
              Daily volume target ($, 0 = off)
              <input type="number" min={0} step={1000} defaultValue={config?.perpsFarmDailyVolumeUsd ?? 0}
                onBlur={setNum('perpsFarmDailyVolumeUsd')}
                className="mt-1 w-full rounded-md border border-krypt-border bg-krypt-surface2 px-2 py-1 text-xs text-white outline-none focus:border-krypt-purple/60" />
            </label>
            <label className="col-span-2 text-[11px] text-krypt-dim">
              Stop for good after this much total volume ($, 0 = off)
              <input type="number" min={0} step={10} defaultValue={config?.perpsFarmLifetimeVolumeUsd ?? 60}
                onBlur={setNum('perpsFarmLifetimeVolumeUsd')}
                className="mt-1 w-full rounded-md border border-krypt-border bg-krypt-surface2 px-2 py-1 text-xs text-white outline-none focus:border-krypt-purple/60" />
            </label>
            <label className="col-span-2 text-[11px] text-krypt-dim">
              Only farm when maker fee ≤ (bps, 0 = off)
              <input type="number" min={0} max={100} step={0.1} defaultValue={config?.perpsFarmMaxFeeBps ?? 0}
                onBlur={setNum('perpsFarmMaxFeeBps')}
                className="mt-1 w-full rounded-md border border-krypt-border bg-krypt-surface2 px-2 py-1 text-xs text-white outline-none focus:border-krypt-purple/60" />
              <span className="mt-1 block text-[10px] leading-snug text-krypt-dim">
                Farming cost ≈ the maker fee (5 bps at Tier-0 as of Jul 2026) minus captured spread.
                For a one-time $50-volume reward that's pennies. For anything beyond it, farming is a
                slow bleed — set a cap and the farmer stays idle until fees actually make volume free.
                0 = farm regardless of fee.
              </span>
            </label>
          </div>
        </div>
        <div>
          <div className="grid grid-cols-3 gap-2">
            <Stat label="Volume today" value={f ? `$${f.today.volumeUsd.toLocaleString()}` : '…'} />
            <Stat label="Fees today" value={f ? fmtUsd(-f.today.feesUsd, { sign: true }) : '…'} />
            <Stat label="Net today" value={f ? fmtUsd(f.today.netUsd, { sign: true }) : '…'} />
            <Stat label="Cost / volume" value={f ? `${f.today.costBps.toFixed(1)} bp` : '…'} />
            <Stat label="Fills" value={f ? String(f.today.fills) : '…'} />
            <Stat label="Inventory" value={f ? `${f.inventoryContracts} ct` : '…'} />
            <Stat
              label="Maker fee"
              value={f ? (f.makerFeeBps != null ? `${f.makerFeeBps.toFixed(1)} bp` : '~5 bp*') : '…'}
            />
            <Stat label="Fee cap" value={f && f.maxFeeBps > 0 ? `${f.maxFeeBps} bp` : 'off'} />
          </div>
          <div className="mt-2 space-y-1 text-[11px] text-krypt-dim">
            {f?.liveOrders.map((o) => (
              <div key={o.side} className="font-mono">
                resting {o.side === 'bid' ? 'BUY' : 'SELL'} {o.contracts} @ ${o.price.toFixed(4)}
              </div>
            ))}
            {/* The reward is one-time: past it, every leg costs ~5 bps for nothing. */}
            {f && (f.lifetimeTargetUsd ?? 0) > 0 && (
              <div data-testid="farm-lifetime">
                Reward volume: {f.lifetimeVolumeUsd != null ? fmtUsd(f.lifetimeVolumeUsd) : '—'} of {fmtUsd(f.lifetimeTargetUsd ?? 0)}
                {f.rewardReached && <span className="text-krypt-win"> — reached; claim the reward in Kalshi</span>}
              </div>
            )}
            {f?.halted && <div className="text-krypt-warn">⚠ {f.haltReason}</div>}
            {!f?.halted && f?.lastError && <div className="text-krypt-warn">⚠ {f.lastError}</div>}
            {f?.maintenanceWindow && <div className="text-krypt-warn">⚠ Kalshi maintenance window — standing down</div>}
            {f && f.makerFeeBps == null && f.maxFeeBps > 0 && (
              <div>* maker fee assumed at Tier-0 (5 bp) until real fills measure it</div>
            )}
          </div>
          <button
            onClick={() => void flatten()}
            disabled={flattening || !f || (f.inventoryContracts === 0 && f.liveOrders.length === 0)}
            className="mt-3 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-krypt-dim transition-colors hover:text-white disabled:opacity-50"
          >
            {flattening ? 'Flattening…' : 'Cancel quotes + flatten inventory'}
          </button>
          <p className="mt-2 text-[10px] leading-relaxed text-krypt-dim">
            The math: maker fee is 5 bps of notional per side (Kalshi's advertised tiered cuts had
            not reached retail accounts as of mid-Jul 2026 — the farmer measures the REAL fee from
            its own fills) minus ~1–3 bps captured spread. $50 of volume for the signup reward costs
            a few cents; there is no ongoing volume reward for retail perps, so farming past the
            coupon only burns fees. The farmer measures its real cost live and stops the moment it
            exceeds the cap. The perps wallet is separate from your event balance: transfer funds on
            Kalshi before arming.
          </p>
        </div>
      </div>
    </Card>
  );
}

function WalletCard({ w, live }: { w: PerpsWallet | null; live: boolean }) {
  return (
    <Card
      header={
        <div className="flex flex-wrap items-center justify-between gap-1">
          <div className="text-xs uppercase tracking-wider text-krypt-muted">Perpetuals wallet</div>
          <div className="text-[10px] text-krypt-dim">
            {w?.env ? `${w.env} · ` : ''}separate wallet from your main Kalshi cash
          </div>
        </div>
      }
    >
      {w ? (
        <>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <Stat label="Balance" value={fmtUsd(w.settledUsd)} />
            <Stat label="Available to trade" value={fmtUsd(w.availableUsd)} />
            <Stat label="Open positions" value={fmtUsd(w.positionValueUsd)} />
            <Stat label="In resting orders" value={fmtUsd(w.restingMarginUsd)} />
          </div>
          <div className="mt-2 text-[11px] text-krypt-dim">
            Fund this wallet by transferring cash to Perpetuals on Kalshi — money in your main event-market
            balance can’t be traded here, and vice versa.
          </div>
        </>
      ) : !live ? (
        <div className="text-xs leading-relaxed text-krypt-dim">
          Paper has no perps wallet. In Live, your real Perpetuals wallet balance shows here.
        </div>
      ) : (
        <div className="text-xs leading-relaxed text-krypt-dim">
          Perps wallet unavailable — this needs API keys on an account with margin (perpetuals) enabled.
          Once enabled, transfer funds into your Perpetuals wallet on Kalshi and the balance shows here.
        </div>
      )}
    </Card>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg bg-krypt-surface2/60 p-2">
      <div className="text-[10px] uppercase tracking-wide text-krypt-dim">{label}</div>
      <div className="font-mono text-sm text-white">{value}</div>
    </div>
  );
}

// ── Market browser ─────────────────────────────────────────────────────────

/** Dollars per contract: 4 dp under $100 (crypto contracts are fractions of a
 *  coin, priced to the 0.0001 tick), 2 dp above. */
export function fmtPx(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—';
  return v >= 100 ? `$${v.toLocaleString(undefined, { maximumFractionDigits: 2, minimumFractionDigits: 2 })}` : `$${v.toFixed(4)}`;
}

export function fmtCompactUsd(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—';
  const a = Math.abs(v);
  if (a >= 1e9) return `$${(v / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `$${(v / 1e6).toFixed(1)}M`;
  if (a >= 1e3) return `$${(v / 1e3).toFixed(1)}K`;
  return `$${v.toFixed(0)}`;
}

export function fmtBps(v: number | null | undefined, dp = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—';
  return `${v > 0 ? '+' : ''}${v.toFixed(dp)} bp`;
}

const fmtLev = (v: number | null | undefined): string =>
  (v === null || v === undefined || !Number.isFinite(v) ? '—' : `${v.toFixed(1)}x`);

type SortKey = 'title' | 'last' | 'indexPerUnit' | 'basisBps' | 'fundingRateBps' | 'volume24hUsd' | 'openInterestUsd' | 'leverageLong';

const COLUMNS: { key: SortKey; label: string; title?: string }[] = [
  { key: 'title', label: 'Market' },
  { key: 'last', label: 'Last / bid–ask', title: 'Dollars per contract. A dash = nobody is quoting it.' },
  { key: 'indexPerUnit', label: 'Index', title: "Kalshi's reference (index) price per unit of the underlying." },
  { key: 'basisBps', label: 'Basis', title: 'Mid vs index, computed from Kalshi’s own quotes. Not a trade signal.' },
  { key: 'fundingRateBps', label: 'Funding', title: "Last finalized funding rate per period (Kalshi's). 0 is real: the deadband zeroed it." },
  { key: 'volume24hUsd', label: '24h vol' },
  { key: 'openInterestUsd', label: 'Open int.' },
  { key: 'leverageLong', label: 'Lev. L/S', title: "Kalshi's leverage estimate for a small position." },
];

/** Nulls last, whichever way the column sorts: a dash is never "the lowest". */
export function sortRows(rows: PerpsMarketRow[], key: SortKey, dir: 1 | -1): PerpsMarketRow[] {
  return [...rows].sort((a, b) => {
    const x = a[key];
    const y = b[key];
    if (x === null || x === undefined) return (y === null || y === undefined) ? 0 : 1;
    if (y === null || y === undefined) return -1;
    if (typeof x === 'string' && typeof y === 'string') return x.localeCompare(y) * dir;
    return ((x as number) - (y as number)) * dir;
  });
}

export function filterRows(
  rows: PerpsMarketRow[], q: { cls: string; search: string; activeOnly: boolean },
): PerpsMarketRow[] {
  const s = q.search.trim().toLowerCase();
  return rows.filter((r) => (!q.activeOnly || r.active)
    && (q.cls === 'all' || r.assetClass === q.cls)
    && (!s || r.ticker.toLowerCase().includes(s) || r.title.toLowerCase().includes(s)));
}

export function MarketsCard() {
  const [view, setView] = useState<PerpsMarketsView | null>(null);
  const [failed, setFailed] = useState(false);
  const [assetCls, setAssetCls] = useState('all');
  const [search, setSearch] = useState('');
  const [activeOnly, setActiveOnly] = useState(true);
  const [sort, setSort] = useState<{ key: SortKey; dir: 1 | -1 }>({ key: 'volume24hUsd', dir: -1 });

  useEffect(() => {
    let alive = true;
    const load = async () => {
      // A minimized window asks Kalshi for nothing.
      if (!isWindowVisible() || !window.krypt.perps.markets) return;
      try {
        const v = await window.krypt.perps.markets();
        if (!alive) return;
        if (v) { setView(v); setFailed(false); } else setFailed(true);
      } catch {
        if (alive) setFailed(true);
      }
    };
    void load();
    const t = setInterval(() => void load(), MARKETS_POLL_MS);
    return () => { alive = false; clearInterval(t); };
  }, []);

  const classes = useMemo(
    () => Array.from(new Set((view?.rows ?? []).map((r) => r.assetClass))).sort(),
    [view],
  );
  const rows = useMemo(
    () => sortRows(filterRows(view?.rows ?? [], { cls: assetCls, search, activeOnly }), sort.key, sort.dir),
    [view, assetCls, search, activeOnly, sort],
  );
  const onSort = (key: SortKey) => setSort((s) => ({ key, dir: s.key === key ? (s.dir === 1 ? -1 : 1) : (key === 'title' ? 1 : -1) }));

  return (
    <Card header={
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs uppercase tracking-wider text-krypt-muted">Perps markets</div>
        <div className="text-[10px] text-krypt-dim" data-testid="perps-markets-asof">
          {view?.asOf ? `Kalshi public data · ${new Date(view.asOf).toLocaleTimeString()}` : 'Kalshi public data'}
          {view?.stale && <span className="ml-1 text-krypt-warn">· couldn&apos;t refresh, showing the last list</span>}
        </div>
      </div>
    }>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2 top-1.5 h-3.5 w-3.5 text-krypt-dim" />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search ticker or name"
            className="w-48 rounded-md border border-krypt-border bg-krypt-surface2 py-1 pl-7 pr-2 text-xs text-white outline-none focus:border-krypt-purple/60"
          />
        </div>
        <select
          value={assetCls}
          onChange={(e) => setAssetCls(e.target.value)}
          className="rounded-md border border-krypt-border bg-krypt-surface2 px-2 py-1 text-xs text-white outline-none"
          aria-label="Asset class"
        >
          <option value="all">All classes</option>
          {classes.map((c) => <option key={c} value={c}>{c}</option>)}
        </select>
        <label className="flex items-center gap-1.5 text-[11px] text-krypt-muted">
          <input type="checkbox" checked={activeOnly} onChange={(e) => setActiveOnly(e.target.checked)} />
          Trading now only
        </label>
        <span className="ml-auto text-[10px] text-krypt-dim">{view ? `${rows.length} of ${view.rows.length}` : ''}</span>
      </div>

      {!view ? (
        <div className="text-xs text-krypt-dim">{failed ? "Couldn't reach the trading engine for market data." : 'Loading Kalshi perps markets…'}</div>
      ) : view.rows.length === 0 ? (
        <div className="text-xs text-krypt-dim">{view.error ?? 'No perps markets came back from Kalshi.'}</div>
      ) : (
        <div className="max-h-[420px] overflow-auto rounded-lg border border-white/[0.06]">
          <table className="w-full text-[11px]" data-testid="perps-markets-table">
            <thead className="sticky top-0 bg-krypt-surface2 text-[10px] uppercase tracking-wide text-krypt-dim">
              <tr>
                {COLUMNS.map((c) => (
                  <th key={c.key} title={c.title} className="cursor-pointer select-none px-2 py-1.5 text-left font-medium hover:text-white" onClick={() => onSort(c.key)}>
                    {c.label}{sort.key === c.key ? (sort.dir === 1 ? ' ▲' : ' ▼') : ''}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.ticker} className={cls('border-t border-white/[0.04]', !r.active && 'opacity-50')}>
                  <td className="px-2 py-1">
                    <div className="text-white">{r.title}</div>
                    <div className="font-mono text-[10px] text-krypt-dim">
                      {r.ticker} · {r.assetClass}
                      {!r.active && ' · not trading'}
                      {r.active && r.sessionOpen === false && ' · session closed'}
                    </div>
                  </td>
                  <td className="px-2 py-1 font-mono">
                    <div className="text-white">{fmtPx(r.last)}</div>
                    <div className="text-[10px] text-krypt-dim">{fmtPx(r.bid)} / {fmtPx(r.ask)}</div>
                  </td>
                  <td className="px-2 py-1 font-mono text-krypt-muted">
                    {r.indexPerUnit !== null ? `$${r.indexPerUnit.toLocaleString(undefined, { maximumFractionDigits: r.indexPerUnit >= 100 ? 2 : 4 })}` : '—'}
                  </td>
                  <td className="px-2 py-1 font-mono text-krypt-muted">{fmtBps(r.basisBps, 1)}</td>
                  <td className="px-2 py-1 font-mono text-krypt-muted" title={r.fundingTime ? `Finalized ${new Date(r.fundingTime).toLocaleString()}` : 'No funding print in the last day'}>
                    {fmtBps(r.fundingRateBps)}
                  </td>
                  <td className="px-2 py-1 font-mono text-krypt-muted">{fmtCompactUsd(r.volume24hUsd)}</td>
                  <td className="px-2 py-1 font-mono text-krypt-muted">{fmtCompactUsd(r.openInterestUsd)}</td>
                  <td className="px-2 py-1 font-mono text-krypt-muted">{fmtLev(r.leverageLong)} / {fmtLev(r.leverageShort)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-2 text-[10px] leading-relaxed text-krypt-dim">
        Read-only market data — there is no trade button here. Prices are dollars per contract; a dash
        means nobody is quoting it. Funding is Kalshi&apos;s last finalized rate per funding period; basis
        and leverage are Kalshi&apos;s numbers or computed from them, not trade signals.
      </p>
    </Card>
  );
}

// ── Positions & risk (Live only) ───────────────────────────────────────────

export function RiskCard({ live }: { live: boolean }) {
  const [view, setView] = useState<PerpsRiskView | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let alive = true;
    setView(null);
    const load = async () => {
      if (!isWindowVisible() || !window.krypt.perps.risk) return;
      try {
        const v = await window.krypt.perps.risk();
        if (!alive) return;
        if (v) { setView(v); setFailed(false); } else setFailed(true);
      } catch {
        if (alive) setFailed(true);
      }
    };
    void load();
    // Paper needs one answer (the reason); only Live keeps polling.
    const t = live ? setInterval(() => void load(), RISK_POLL_MS) : null;
    return () => { alive = false; if (t) clearInterval(t); };
  }, [live]);

  const header = (
    <div className="flex items-center gap-2">
      <ShieldAlert className="h-3.5 w-3.5 text-krypt-purple" />
      <div className="text-xs uppercase tracking-wider text-krypt-muted">Positions &amp; risk</div>
    </div>
  );

  if (!view) {
    return (
      <Card header={header}>
        <div className="text-xs text-krypt-dim">{failed ? "Couldn't reach the trading engine." : 'Loading…'}</div>
      </Card>
    );
  }
  if (!view.available) {
    return (
      <Card header={header}>
        <div className="text-xs leading-relaxed text-krypt-dim" data-testid="perps-risk-reason">{view.reason}</div>
      </Card>
    );
  }
  const { positions, account, errors } = view;
  return (
    <Card header={header}>
      <div className="mb-3 grid grid-cols-3 gap-2">
        <Stat label="Account leverage" value={fmtLev(account?.accountLeverage)} />
        <Stat label="Position notional" value={fmtUsd(account?.totalNotionalUsd)} />
        <Stat label="Maintenance margin" value={fmtUsd(account?.totalMaintenanceUsd)} />
      </div>
      {errors.risk && <div className="mb-2 text-[11px] text-krypt-warn">Risk numbers unavailable: {errors.risk}.</div>}
      {errors.funding && <div className="mb-2 text-[11px] text-krypt-warn">Funding history unavailable: {errors.funding}.</div>}
      {positions === null ? (
        <div className="text-xs text-krypt-warn" data-testid="perps-positions-error">
          — Positions couldn&apos;t be read{errors.positions ? `: ${errors.positions}` : ''}.
        </div>
      ) : positions.length === 0 ? (
        <div className="text-xs text-krypt-dim">No open perps positions.</div>
      ) : (
        <div className="overflow-auto rounded-lg border border-white/[0.06]">
          <table className="w-full text-[11px]" data-testid="perps-positions-table">
            <thead className="bg-krypt-surface2 text-[10px] uppercase tracking-wide text-krypt-dim">
              <tr>
                {['Position', 'Entry → mark', 'Unrealized', 'Est. liquidation', 'Distance', 'Margin / lev.', `Funding ${view.fundingDays}d`].map((h) => (
                  <th key={h} className="px-2 py-1.5 text-left font-medium">{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {positions.map((p) => (
                <tr key={`${p.subaccount}:${p.ticker}`} className={cls('border-t border-white/[0.04]', p.nearLiquidation && 'bg-krypt-loss/10')}>
                  <td className="px-2 py-1">
                    <div className={p.side === 'long' ? 'text-krypt-win' : 'text-krypt-loss'}>{p.side.toUpperCase()} {p.contracts}</div>
                    <div className="font-mono text-[10px] text-krypt-dim">{p.ticker}{p.subaccount ? ` · sub ${p.subaccount}` : ''}</div>
                  </td>
                  <td className="px-2 py-1 font-mono text-krypt-muted">{fmtPx(p.entryPrice)} → {fmtPx(p.markPrice)}</td>
                  <td className="px-2 py-1 font-mono">{fmtUsd(p.unrealizedPnlUsd, { sign: true })}</td>
                  <td className="px-2 py-1 font-mono text-krypt-muted" title={p.isPortfolio ? 'Margined jointly with other positions: Kalshi reports no per-position liquidation price.' : "Kalshi's own estimate"}>
                    {fmtPx(p.liquidationPrice)}
                  </td>
                  <td className={cls('px-2 py-1 font-mono', p.nearLiquidation ? 'font-semibold text-krypt-loss' : 'text-krypt-muted')}>
                    {p.liqDistancePct !== null ? `${p.liqDistancePct.toFixed(1)}%` : '—'}
                    <div className="text-[10px] text-krypt-dim">{fmtUsd(p.liqDistanceUsd)}</div>
                  </td>
                  <td className="px-2 py-1 font-mono text-krypt-muted">{fmtUsd(p.maintenanceMarginUsd)} / {fmtLev(p.leverage)}</td>
                  <td className="px-2 py-1 font-mono text-krypt-muted">{fmtUsd(p.funding30dUsd, { sign: true })}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {positions?.some((p) => p.nearLiquidation) && (
        <div className="mt-2 flex items-center gap-1.5 text-[11px] font-semibold text-krypt-loss" data-testid="perps-liq-warning">
          <AlertTriangle className="h-3.5 w-3.5" />
          A position is within {view.liqWarnPct}% of Kalshi&apos;s estimated liquidation price.
        </div>
      )}
      <p className="mt-2 text-[10px] leading-relaxed text-krypt-dim">
        Read-only. Liquidation prices, margin and unrealized P&amp;L are Kalshi&apos;s own numbers; distance is
        computed from them. A dash means Kalshi didn&apos;t report it (e.g. positions margined together).
      </p>
    </Card>
  );
}
