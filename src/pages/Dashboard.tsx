import { useEffect, useState } from 'react';
import { say } from '../utils/words';
import { AlertTriangle, TrendingDown, TrendingUp } from 'lucide-react';
import { Area, AreaChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import type { PnlPoint } from '@shared/types';
import { useApp } from '../state/AppStateProvider';
import { Card, Empty, Page, ShareButton } from '../components/common';
import { cls, fmtCents, fmtPct, fmtRelative, fmtSigned, fmtUsd } from '../utils/format';
import { computeTradeWarnings } from '../utils/warnings';
import { BOOK_LABEL, bookEnvOf, isLive } from '../utils/account';
import { balanceView } from '../utils/balance';
import { bragText } from '../utils/brag';
import { hitRateCounted } from '../utils/stats';
import { runningEngines } from '../utils/liveEngines';
import { openSettingsOn, type SettingsTab } from '../utils/settingsTab';
import { WhyNotTrading } from '../components/WhyNotTrading';
import type { PageId } from '../App';

interface DashboardProps {
  onNav: (p: PageId) => void;
}

export function DashboardPage({ onNav }: DashboardProps) {
  const { account, scannerStats, signals, positions, backend, credentialsAll, config } = useApp();
  const [series, setSeries] = useState<PnlPoint[]>([]);
  const mode = config?.accountMode;
  // 15-minute crypto and the user's strategies keep their own positions, which
  // the lists on this page never held: a strategy with a filled order showed
  // "Nothing open" here. One line names them and links to where they are.
  const [c15, setC15] = useState<{ open: number; wins: number; losses: number; pnlUsd: number } | null>(null);
  useEffect(() => {
    let mounted = true;
    const load = async () => {
      try {
        const s = await window.krypt.crypto15m.status();
        if (mounted && s?.stats) {
          setC15({ open: s.stats.openCount ?? 0, wins: s.stats.wins ?? 0, losses: s.stats.losses ?? 0, pnlUsd: s.stats.realizedPnlUsd ?? 0 });
        }
      } catch { /* engine starting: the line stays hidden */ }
    };
    void load();
    const i = window.setInterval(load, 15000);
    return () => { mounted = false; window.clearInterval(i); };
  }, [mode]);
  const c15Busy = !!c15 && (c15.open > 0 || c15.wins + c15.losses > 0);
  const others = runningEngines(config).filter((e) => e.id !== 'bot');

  useEffect(() => {
    let mounted = true;
    const load = async () => {
      try {
        const s = await window.krypt.data.pnlSeries(168);
        if (mounted) setSeries(s);
      } catch {   }
    };
    // A Paper ↔ Live switch is a different book: drop the old curve at once
    // and read the new one, rather than drawing one book's equity for up to
    // 30 s under the other's label.
    setSeries([]);
    void load();
    const i = window.setInterval(load, 30000);
    return () => {
      mounted = false;
      window.clearInterval(i);
    };
  }, [mode]);

  const openPos = positions.filter(
    (p) => !p.resolved
      && p.status !== 'dry_run'
      && (p.status === 'filled' || p.status === 'partial' || p.status === 'submitted'),
  );
  // The engine's max-open-positions cap only counts bot-managed positions in the
  // ACTIVE book (paper or live) — imported/external rows and the other book's
  // rows don't eat cap slots (db.count_open_bot_positions). Mirror that filter
  // so "X / cap" compares the same quantity the engine does.
  const book = bookEnvOf(config);
  // Hand trades from the Terminal ('manual') take no slot either: the page
  // said "25 of 25 bot slots used" while the bot was still opening positions.
  const botOpenPos = openPos.filter(
    (p) => p.signalSource !== 'external' && p.signalSource !== 'manual' && (!config || p.kalshiEnv === book),
  );
  const externalOpenCount = openPos.length - botOpenPos.length;
  // This book's settlements only: a paper win listed beside the Live balance
  // reads as real money won.
  const recentResolved = positions
    .filter((p) => p.resolved && (!config || p.kalshiEnv === book))
    .slice(0, 5);

  const issues: { label: string; tone: 'warn' | 'bad'; cta?: { label: string; page: PageId; tab?: SettingsTab } }[] = [];
  const hasKeys = !!credentialsAll?.production?.hasApiKey && !!credentialsAll?.production?.hasRsaKey;
  const live = isLive(config);
  const bal = balanceView(account, {
    config, authOk: backend.authOk, hasKeys: credentialsAll ? hasKeys : null,
    engineRunning: backend.status === 'running',
  });
  const brag = (t: string): string => bragText(t, live);
  if (live && !hasKeys) {
    issues.push({
      label: 'The app is Live but no Kalshi key is saved, so nothing can trade. Add a key, or switch back to Paper.',
      tone: 'bad',
      cta: { label: 'Add key', page: 'api' },
    });
  } else if (live && !backend.authOk) {
    issues.push({
      label: 'Kalshi did not accept your saved key.',
      tone: 'bad',
      cta: { label: 'Re-test', page: 'api' },
    });
  }
  if (config && !config.enableTrading && (hasKeys || !live)) {
    // A new install: the main bot is one way to trade here and follows nothing
    // until its owner picks what. "Press Start Trading" alone sent newcomers
    // to a bot that could not trade.
    const noSignals = !config.tradeWhales && !config.tradeMomentum && !config.tradeConvergence;
    issues.push({
      label: others.length
        ? `The main bot is paused. Still running: ${others.map((e) => e.label).join(', ')}.`
        : noSignals
          ? 'The main bot is off and follows no signals yet. Pick what it follows in Settings, under Bot signals, then press Start Trading.'
          : 'The bot is paused. Press Start Trading in the top bar to run it.',
      tone: 'warn',
      cta: !others.length && noSignals ? { label: 'Open Settings', page: 'settings', tab: 'signals' } : undefined,
    });
  }
  if (backend.status !== 'running' && backend.status !== 'starting') {
    issues.push({
      label: `Backend is ${say(backend.status)}${backend.lastError ? ` — ${backend.lastError}` : ''}`,
      tone: 'bad',
    });
  }
  for (const tw of computeTradeWarnings(config, account)) {
    issues.push({
      label: tw.message,
      tone: tw.severity === 'block' ? 'bad' : 'warn',
      cta: tw.page ? { label: tw.fixLabel ?? 'Fix', page: tw.page, tab: tw.tab } : undefined,
    });
  }

  // Every balance delta below is null when the balance is unknown — no key in
  // Live, auth failed, the engine starting — so none is ever computed from a
  // placeholder $0.00 (utils/balance.ts).
  const alltimePnl = bal.alltimePnlUsd;
  const decided = (account?.wins ?? 0) + (account?.losses ?? 0);
  const winRate = decided > 0 ? `${(account?.winRate ?? 0).toFixed(1)}%` : '—';
  const shareText = alltimePnl === null ? null : brag(
    `All-time on Krypt Trader: ${fmtUsd(alltimePnl, { sign: true })}`
    + (bal.roiPct !== null ? ` (${fmtPct(bal.roiPct)})` : '')
    + (decided > 0 ? `, ${winRate} win rate (${account?.wins ?? 0}W / ${account?.losses ?? 0}L)` : '')
    + '. Free Kalshi auto-trader by @YuhgoSlavia · krypt.cc/tools/trader',
  );

  return (
    <Page title="Dashboard">
      {issues.length > 0 && (
        <ul aria-label="Needs attention" className="mb-4 divide-y divide-krypt-border rounded-lg border border-krypt-border bg-krypt-surface">
          {issues.map((i) => (
            <li key={i.label} className="flex items-center gap-3 px-4 py-2.5 text-sm text-white">
              <AlertTriangle className={cls('h-4 w-4 shrink-0', i.tone === 'bad' ? 'text-krypt-loss' : 'text-krypt-warn')} />
              <span className="flex-1">{i.label}</span>
              {i.cta && (
                <button
                  onClick={() => { if (i.cta!.tab) openSettingsOn(i.cta!.tab); onNav(i.cta!.page); }}
                  className="krypt-btn-default px-2.5 py-1 text-xs"
                >
                  {i.cta.label}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}

      <div className="krypt-flat flex items-start py-4 pr-3">
        <dl className="grid flex-1 grid-cols-2 gap-y-4 divide-krypt-border lg:grid-cols-4 lg:divide-x">
          <Figure label="Cash" value={bal.known ? fmtUsd(bal.cashUsd) : '—'}
            note={bal.known ? (account?.balanceSyncing ? 'Updating after a fill' : 'Free to trade') : bal.why ?? undefined} />
          <Figure label="In positions" value={bal.known ? fmtUsd(bal.portfolioUsd) : '—'}
            note={`${botOpenPos.length} of ${config?.maxOpenPositions ?? 25} bot slots used`
              + (externalOpenCount > 0 ? `, ${externalOpenCount} other` : '')} />
          <Figure label="All-time P&L" value={alltimePnl === null ? '—' : fmtUsd(alltimePnl, { sign: true })}
            tone={alltimePnl === null ? undefined : alltimePnl >= 0 ? 'good' : 'bad'}
            note={bal.known ? (bal.roiPct !== null ? fmtPct(bal.roiPct) : 'Starts with the first saved balance') : undefined} />
          <Figure label="Win rate" value={winRate}
            note={decided > 0 ? `${account?.wins ?? 0} won, ${account?.losses ?? 0} lost` : 'No settled trades yet'} />
        </dl>
        {shareText && <ShareButton text={shareText} />}
      </div>

      <div className="mt-4 grid items-start gap-4 lg:grid-cols-3">
        <div className="flex flex-col gap-4 lg:col-span-2">
          <Card header={<Heading title="Open positions" action="All positions" onClick={() => onNav('positions')} />}>
            {botOpenPos.length === 0 ? (
              <p className="text-sm text-krypt-muted">
                {c15Busy && c15!.open > 0 ? 'The main bot has nothing open.' : 'Nothing open. Positions the bot takes show up here.'}
              </p>
            ) : (
              <div className="-mx-5 -my-5 overflow-x-auto rounded-b-2xl">
                <table className="krypt-table">
                  <thead>
                    <tr><th className="pl-5">Market</th><th>Side</th><th className="text-right">Contracts</th>
                      <th className="text-right">Entry</th><th className="text-right">Now</th><th className="pr-5 text-right">P&amp;L</th></tr>
                  </thead>
                  <tbody>
                    {botOpenPos.slice(0, 8).map((p) => (
                      <tr key={p.id}>
                        <td className="w-full max-w-0 truncate pl-5" title={`${p.title} (${p.ticker})`}>{p.title || p.ticker}</td>
                        <td>{p.direction.toUpperCase()}</td>
                        <td className="text-right font-mono">
                          {p.status === 'submitted' ? <span className="text-krypt-muted">pending</span> : p.filledContracts}
                        </td>
                        <td className="text-right font-mono">{fmtCents(p.avgFillPriceCents ?? p.limitPriceCents)}</td>
                        <td className="text-right font-mono">{p.markPriceCents === null ? '—' : fmtCents(p.markPriceCents)}</td>
                        <td className={cls('pr-5 text-right font-mono', pnlTone(p.livePnlUsd))}>
                          {p.livePnlUsd === null ? '—' : fmtUsd(p.livePnlUsd, { sign: true })}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>

          {c15Busy && c15 && (
            <div className="flex items-center gap-3 rounded-lg border border-krypt-border bg-krypt-surface px-4 py-2.5 text-sm" data-testid="dash-c15">
              <span className="flex-1 text-krypt-muted">
                15-minute crypto and your strategies keep their own list:{' '}
                <span className="text-white">{c15.open} open</span>, {c15.wins} won, {c15.losses} lost,{' '}
                <span className={cls('font-mono', pnlTone(c15.pnlUsd))}>{fmtUsd(c15.pnlUsd, { sign: true })}</span> so far.
              </span>
              <button onClick={() => onNav('crypto15m')} className="krypt-btn-default px-2.5 py-1 text-xs">See them</button>
            </div>
          )}

          <Card header={<Heading title="Balance, last 7 days" />}>
            {series.length < 3 ? (
              <p className="text-sm text-krypt-muted">Not enough history yet. This fills in while the app runs.</p>
            ) : (
              <div className="h-52">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={series}>
                    <XAxis dataKey="at" hide />
                    <YAxis
                      domain={['dataMin - 5', 'dataMax + 5']}
                      tickFormatter={(v) => `${Math.round(v)}`}
                      width={52}
                      tick={{ fill: '#7C818A', fontSize: 12 }}
                      axisLine={false}
                      tickLine={false}
                    />
                    <Tooltip
                      labelStyle={{ color: '#A0A4AB' }} itemStyle={{ color: '#FFFFFF' }} contentStyle={{
                        background: '#1A1C20',
                        border: '1px solid rgba(255,255,255,0.16)',
                        borderRadius: 6,
                        fontSize: 12,
                      }}
                      formatter={(v: number) => [`${v.toFixed(2)}`, 'Balance']}
                      labelFormatter={(v) => fmtRelative(String(v))}
                    />
                    <Area type="monotone" dataKey="totalUsd" stroke="#A855F7" strokeWidth={1.5} fill="#A855F7" fillOpacity={0.08} isAnimationActive={false} />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            )}
          </Card>

          <Card header={<Heading title="Recent results" action="History" onClick={() => onNav('history')} />}>
            {recentResolved.length === 0 ? (
              <p className="text-sm text-krypt-muted">No settled trades yet in the {BOOK_LABEL[book]} book.</p>
            ) : (
              <ul className="-my-2 divide-y divide-krypt-border">
                {recentResolved.map((p) => (
                  <li key={p.id} className="flex items-center gap-3 py-2 text-sm">
                    {p.outcomeCorrect === 1 ? <TrendingUp className="h-4 w-4 shrink-0 text-krypt-win" />
                      : p.outcomeCorrect === 0 ? <TrendingDown className="h-4 w-4 shrink-0 text-krypt-loss" />
                        : <span className="h-4 w-4 shrink-0" />}
                    <span className="min-w-0 flex-1 truncate" title={p.ticker}>{p.title || p.ticker}</span>
                    <span className={cls('font-mono', pnlTone(p.pnlUsd))}>
                      {p.pnlUsd === null ? '—' : fmtUsd(p.pnlUsd, { sign: true })}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Card>
        </div>

        <div className="flex flex-col gap-4">
          <WhyNotTrading />
          <Card header={<Heading title="Latest signals" action="All signals" onClick={() => onNav('signals')} />}>
            {signals.length === 0 ? (
              <p className="text-sm text-krypt-muted">None yet. The scanners need a few minutes after launch.</p>
            ) : (
              <ul className="-my-2 divide-y divide-krypt-border">
                {signals.slice(0, 6).map((s) => (
                  <li key={`${s.source}:${s.id}`} className="py-2 text-sm">
                    <div className="truncate" title={s.ticker}>{s.title || s.ticker}</div>
                    <div className="mt-0.5 flex gap-2 text-xs text-krypt-muted">
                      <span className="capitalize">{say(s.source)}</span>
                      <span className="font-mono">{s.direction.toUpperCase()} {s.priceCents}¢</span>
                      <span className="font-mono" title="Edge the scanner claims, in points">{fmtSigned(s.edgePts)}</span>
                      {s.traded && <span className="ml-auto text-krypt-accent">Traded</span>}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </Card>
          <Card header={<Heading title="Scanner" />}>
            {/* A hit rate over zero settled signals is a number nobody
                produced: a dash, not "0.0%". Counts are real zeros. */}
            <dl className="grid grid-cols-2 gap-x-6 gap-y-3 text-sm">
              <Mini label="Whales seen" value={scannerStats ? `${scannerStats.whales.total}` : '—'} />
              <Mini label="Whale wins" value={hitRateCounted(scannerStats?.whales)} />
              <Mini label="Momentum seen" value={scannerStats ? `${scannerStats.momentum.total}` : '—'} />
              <Mini label="Momentum wins" value={hitRateCounted(scannerStats?.momentum)} />
              <Mini label="Markets" value={scannerStats ? `${scannerStats.marketsTracked}` : '—'} />
              <Mini label="Last scan" value={fmtRelative(scannerStats?.lastTradeScanAt)} />
            </dl>
          </Card>
        </div>
      </div>
    </Page>
  );
}

const pnlTone = (v: number | null): string => (
  v === null || v === 0 ? 'text-krypt-muted' : v > 0 ? 'text-krypt-win' : 'text-krypt-loss'
);

function Heading({ title, action, onClick }: { title: string; action?: string; onClick?: () => void }) {
  return (
    <div className="flex items-center justify-between">
      <h3 className="text-sm font-semibold text-white">{title}</h3>
      {action && <button onClick={onClick} className="text-xs text-krypt-muted hover:text-white">{action}</button>}
    </div>
  );
}

function Figure({ label, value, note, tone }: {
  label: string; value: string; note?: string; tone?: 'good' | 'bad';
}) {
  return (
    <div className="px-5">
      <dt className="text-xs text-krypt-muted">{label}</dt>
      <dd className={cls('mt-1 font-mono text-xl font-medium tabular-nums',
        tone === 'good' ? 'text-krypt-win' : tone === 'bad' ? 'text-krypt-loss' : 'text-white')}>{value}</dd>
      {note && <dd className="mt-0.5 text-xs text-krypt-dim">{note}</dd>}
    </div>
  );
}

function Mini({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <dt className="text-xs text-krypt-muted">{label}</dt>
      <dd className="font-mono text-white">{value}</dd>
    </div>
  );
}
