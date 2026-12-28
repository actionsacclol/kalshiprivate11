import { useMemo } from 'react';
import type { ForecastScore, ForecastScoreboard, McpActivity } from '@shared/market';
import { agentsOf } from '@shared/agents';
import { Card, Empty, Section, StatCard } from '../common';
import { Caveat } from '../terminal/atoms';
import { useApp } from '../../state/AppStateProvider';
import { hubAgentIdentity, tagLabel } from '../../utils/agents';
import { cls, fmtCents, fmtCentsTenths, fmtTimeShort, fmtUsd } from '../../utils/format';
import { say } from '../../utils/words';

/** Results: does the AI beat the market price, and every order and change it tried. */

/** `short`: the same verdict in a table cell (the id itself used to be printed there). */
export const VERDICT: Record<ForecastScore['verdict'], { text: string; short: string; tone: string }> = {
  'too-few': {
    text: 'Not enough settled markets to say anything yet. Keep forecasting — and do not size a position off this.',
    short: 'Too few yet',
    tone: 'text-krypt-muted',
  },
  indistinguishable: {
    text: 'No measurable difference from the market price. The AI’s "edges" are not distinguishable from noise.',
    short: 'No difference',
    tone: 'text-krypt-warn',
  },
  'ai-better': {
    text: 'The AI is ahead of the market price over 100 or more settled events, by more than three standard errors. It could still be luck.',
    short: 'AI ahead',
    tone: 'text-krypt-win',
  },
  'market-better': {
    text: 'The market price beat the AI. When they disagreed, the market was usually right — its edges were not edges.',
    short: 'Market ahead',
    tone: 'text-krypt-loss',
  },
};

const brier = (v: number | null): string => (v === null ? '—' : v.toFixed(4));

export function Scoreboard({ board, error }: { board: ForecastScoreboard | null; error: string | null }) {
  const { config } = useApp();
  const agents = useMemo(() => agentsOf(config), [config]);
  const o = board?.overall;
  return (
    <Section
      title="Does the AI beat the market?"
      description="When a market ends, each AI forecast is compared with the market's price at the time of the forecast. The score is the Brier score: lower is better."
    >
      {error && <Caveat className="mb-3 border-krypt-warn/40 bg-krypt-warn/5 text-krypt-warn">{error}</Caveat>}
      {!board || !o ? (
        <Card><div className="py-6 text-center text-sm text-krypt-muted">Loading…</div></Card>
      ) : board.totalForecasts === 0 ? (
        <Empty
          title="No forecasts yet"
          description="Give your AI its first job, or press Analyse on a market in the Terminal. Each forecast is scored when its market ends."
        />
      ) : (
        <>
          <Card className="mb-3">
            <p className={cls('text-sm', VERDICT[o.verdict].tone)}>{VERDICT[o.verdict].text}</p>
            <p className="mt-1 text-xs text-krypt-dim">
              {/* Past the minimum this read "186 of 30 settled events needed". */}
              {o.nPaired >= board.minScored
                ? <>{o.nPaired} settled events compared</>
                : <>{o.nPaired} of {board.minScored} settled events needed for a verdict</>}
              {o.diffSe !== null && o.diffMean !== null && (
                <> · AI − market Brier {o.diffMean >= 0 ? '+' : ''}{o.diffMean.toFixed(4)} ± {(2 * o.diffSe).toFixed(4)} (2 s.e.)</>
              )}
            </p>
            {!!o.nWideSpread && (
              <p className="mt-1 text-xs text-krypt-dim">
                Settled forecasts not compared with the market, because its bid and ask were too far apart to count as a price: {o.nWideSpread}
              </p>
            )}
          </Card>
          <div className="mb-3 grid gap-3 md:grid-cols-4">
            <StatCard label="AI Brier" value={brier(o.brierAiPaired ?? o.brierAi)}
              hint="On markets that had a two-sided quote" />
            <StatCard label="Market Brier" value={brier(o.brierMarket)}
              hint="The mid at the moment of each forecast" />
            <StatCard
              label="Skill vs market"
              value={o.skill === null ? '—' : `${(o.skill * 100).toFixed(1)}%`}
              accent={o.verdict === 'ai-better' ? 'good' : o.verdict === 'market-better' ? 'bad' : 'neutral'}
              hint=">0 means the AI's error was smaller"
            />
            <StatCard label="Settled / pending"
              value={`${board.scoredMarkets} / ${board.pending}`}
              hint={`${board.totalForecasts} forecasts recorded`} />
          </div>

          <div className="grid gap-3 lg:grid-cols-2">
            <Card header={<span className="text-xs font-medium text-white">By source</span>}>
              <table className="krypt-table">
                <thead>
                  <tr>
                    <th className="krypt-th">Source</th>
                    <th className="krypt-th text-right">Markets</th>
                    <th className="krypt-th text-right">AI</th>
                    <th className="krypt-th text-right">Market</th>
                    <th className="krypt-th">Verdict</th>
                  </tr>
                </thead>
                <tbody>
                  {board.bySource.map((r) => (
                    <tr key={r.source}>
                      <td className="krypt-td">{r.source === 'panel' ? 'Analyse button' : 'MCP agents'}</td>
                      <td className="krypt-td text-right font-mono">{r.nPaired}/{r.n}</td>
                      <td className="krypt-td text-right font-mono">{brier(r.brierAiPaired ?? r.brierAi)}</td>
                      <td className="krypt-td text-right font-mono">{brier(r.brierMarket)}</td>
                      <td className={cls('krypt-td text-xs', VERDICT[r.verdict].tone)}>{VERDICT[r.verdict].short}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Card>
            <Card header={<span className="text-xs font-medium text-white">Calibration — when it said X%, how often was it YES?</span>}>
              {board.buckets.length === 0 ? (
                <p className="py-4 text-center text-xs text-krypt-muted">Nothing settled yet.</p>
              ) : (
                <table className="krypt-table">
                  <thead>
                    <tr>
                      <th className="krypt-th">Said</th>
                      <th className="krypt-th text-right">n</th>
                      <th className="krypt-th text-right">Avg forecast</th>
                      <th className="krypt-th text-right">Happened</th>
                    </tr>
                  </thead>
                  <tbody>
                    {board.buckets.map((b) => (
                      <tr key={b.lo}>
                        <td className="krypt-td font-mono">{Math.round(b.lo * 100)}–{Math.round(b.hi * 100)}%</td>
                        <td className="krypt-td text-right font-mono">{b.n}</td>
                        <td className="krypt-td text-right font-mono">{(b.meanForecast * 100).toFixed(0)}%</td>
                        <td className="krypt-td text-right font-mono">{(b.hitRate * 100).toFixed(0)}%</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>
          </div>

          <Card className="mt-3" header={<span className="text-xs font-medium text-white">Recent forecasts</span>}>
            <table className="krypt-table">
              <thead>
                <tr>
                  <th className="krypt-th w-20">When</th>
                  <th className="krypt-th">Market</th>
                  <th className="krypt-th w-28">By</th>
                  <th className="krypt-th w-16 text-right">AI</th>
                  <th className="krypt-th w-16 text-right">Mid</th>
                  <th className="krypt-th w-20 text-right">Result</th>
                </tr>
              </thead>
              <tbody>
                {board.recent.map((r) => (
                  <tr key={r.id}>
                    <td className="krypt-td text-krypt-muted">{fmtTimeShort(r.createdAt)}</td>
                    <td className="krypt-td">
                      <div className="font-mono text-xs text-white/90">{r.ticker}</div>
                      {r.title && <div className="truncate text-xs text-krypt-dim">{r.title}</div>}
                    </td>
                    <td className="krypt-td text-xs text-krypt-muted">
                      {tagLabel(hubAgentIdentity(r, agents))}
                    </td>
                    <td className="krypt-td text-right font-mono">{fmtCentsTenths(r.fairValueCents)}</td>
                    <td className="krypt-td text-right font-mono">{fmtCentsTenths(r.marketMidCents)}</td>
                    <td className="krypt-td text-right font-mono">
                      {r.outcome === null ? <span className="text-krypt-dim">pending</span>
                        : r.outcome === 1 ? 'YES' : r.outcome === 0 ? 'NO' : `${(r.outcome * 100).toFixed(0)}¢`}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Card>
        </>
      )}
    </Section>
  );
}

export function PaperAndOrders({
  data, error, onReset, names,
}: { data: McpActivity | null; error: string | null; onReset: () => void; names: Record<string, string> }) {
  const paper = data?.paper;
  const unreal = paper?.positions.reduce<number | null>(
    (acc, p) => (acc === null || p.unrealizedUsd === null ? null : acc + p.unrealizedUsd), 0) ?? null;
  return (
    <Section title="Agent activity" description="Every order, script and settings change an agent attempted — refused ones too.">
      {error && <Caveat className="mb-3 border-krypt-warn/40 bg-krypt-warn/5 text-krypt-warn">{error}</Caveat>}
      {paper && (
        <div className="mb-3 grid gap-3 md:grid-cols-4">
          <StatCard label="Paper cash" value={fmtUsd(paper.cashUsd)} hint={`of ${fmtUsd(paper.bankrollUsd)} bankroll`} />
          <StatCard
            label="Paper realised"
            value={fmtUsd(paper.realizedUsd, { sign: true })}
            accent={paper.realizedUsd > 0 ? 'good' : paper.realizedUsd < 0 ? 'bad' : 'neutral'}
            hint="Net of fees, at the real outcome"
          />
          <StatCard
            label="Paper unrealised"
            value={fmtUsd(unreal, { sign: true })}
            hint={unreal === null && paper.positions.length ? 'A held side has no bid to mark at' : `${paper.positions.length} open`}
          />
          <div className="krypt-card flex items-center justify-center">
            <button type="button" onClick={onReset} className="krypt-btn-ghost text-xs">
              Reset it in Settings, Account
            </button>
          </div>
        </div>
      )}
      {paper && paper.positions.length > 0 && (
        <Card className="mb-3" header={<span className="text-xs font-medium text-white">Paper positions</span>}>
          <table className="krypt-table">
            <thead>
              <tr>
                <th className="krypt-th">Market</th>
                <th className="krypt-th w-16">Side</th>
                <th className="krypt-th w-20 text-right">Held</th>
                <th className="krypt-th w-20 text-right">Avg</th>
                <th className="krypt-th w-20 text-right">Bid</th>
                <th className="krypt-th w-24 text-right">Unrealised</th>
              </tr>
            </thead>
            <tbody>
              {paper.positions.map((p) => (
                <tr key={`${p.agentId ?? ''}-${p.ticker}-${p.side}`}>
                  <td className="krypt-td">
                    <div className="font-mono text-xs text-white/90">{p.ticker}</div>
                    {p.title && <div className="truncate text-xs text-krypt-dim">{p.title}</div>}
                    {p.agentId && <div className="text-xs text-krypt-accent">{names[p.agentId] ?? 'deleted agent'}</div>}
                  </td>
                  <td className="krypt-td first-letter:uppercase">{p.side}</td>
                  <td className="krypt-td text-right font-mono">{p.contracts}</td>
                  <td className="krypt-td text-right font-mono">{fmtCents(p.avgCostCents)}</td>
                  <td className="krypt-td text-right font-mono">{fmtCents(p.markCents)}</td>
                  <td className="krypt-td text-right font-mono">{fmtUsd(p.unrealizedUsd, { sign: true })}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}
      {data && data.actions.length > 0 && (
        <Card className="mb-3" header={<span className="text-xs font-medium text-white">Scripts & settings changes</span>}>
          <table className="krypt-table">
            <thead>
              <tr>
                <th className="krypt-th w-20">When</th>
                <th className="krypt-th w-40">Action</th>
                <th className="krypt-th">Detail</th>
              </tr>
            </thead>
            <tbody>
              {data.actions.map((a) => (
                <tr key={a.id}>
                  <td className="krypt-td text-krypt-muted">{fmtTimeShort(a.at)}</td>
                  <td className="krypt-td font-mono text-xs text-white/90">
                    {a.tool}
                    {a.client && <div className="font-sans text-xs text-krypt-dim">{a.client}</div>}
                  </td>
                  <td className={cls('krypt-td text-xs', a.ok ? 'text-krypt-muted' : 'text-krypt-warn')}>
                    {a.ok ? '' : 'Refused: '}{a.summary}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}
      {!data || data.orders.length === 0 ? (
        <Empty title="No agent orders yet" description="Orders an agent places or attempts show up here, with the reason for every refusal." />
      ) : (
        <Card>
          <table className="krypt-table">
            <thead>
              <tr>
                <th className="krypt-th w-20">When</th>
                <th className="krypt-th w-14">Mode</th>
                <th className="krypt-th">Order</th>
                <th className="krypt-th">Result</th>
              </tr>
            </thead>
            <tbody>
              {data.orders.map((o) => (
                <tr key={o.id}>
                  <td className="krypt-td text-krypt-muted">{fmtTimeShort(o.at)}</td>
                  <td className={cls('krypt-td text-xs first-letter:uppercase',
                    o.mode === 'live' ? 'text-krypt-loss' : 'text-krypt-muted')}>{o.mode}</td>
                  <td className="krypt-td">
                    <span className="font-mono text-xs text-white/90">
                      {o.action} {o.count} {o.side.toUpperCase()} {o.ticker} @ {fmtCents(o.priceCents)}
                    </span>
                    <div className="text-xs text-krypt-dim">
                      <span className="text-krypt-accent">{o.agentName ?? (o.agentId ? 'deleted agent' : 'agent')}</span>
                      {o.client ? ` via ${o.client}` : ''}
                    </div>
                  </td>
                  <td className={cls('krypt-td text-xs', o.ok ? 'text-krypt-win' : o.status === 'pending' ? 'text-krypt-accent' : 'text-krypt-warn')}>
                    {o.status && o.status !== 'approved' && (
                      <span className="mr-1 first-letter:uppercase">[{say(o.status)}]</span>
                    )}
                    {o.message}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}
    </Section>
  );
}
