import { useState } from 'react';
import { Lock, ShieldAlert } from 'lucide-react';
import type { TraderConfig } from '@shared/types';
import type { McpStatus } from '@shared/market';
import { Card, ConfirmDialog, NumberInput, Section, Switch } from '../common';
import { liveAgents } from '../../utils/goLive';
import { cls, fmtUsd } from '../../utils/format';

/**
 * Trading and limits: what a connected agent may do. Real money is switched on
 * in one place only, the Go live checklist, which `onGoLive` opens.
 */

/** The permission toggles beyond trading. `danger` ones get a confirmation:
 *  they are the two that let an agent's decision start an engine. */
const PERMS: {
  key: keyof TraderConfig; label: string; description: string; danger?: string;
}[] = [
  {
    key: 'mcpAllowResearch',
    label: 'Read collected data & run backtests',
    description: 'Recorded 15m signals and ticks, whale trades, momentum alerts, your trade history; the same backtesters as the Backtest page. Read-only — nothing is saved or traded.',
  },
  {
    key: 'mcpAllowScripts',
    label: 'Write & backtest strategy scripts',
    description: 'Read the script guide, write scripts, validate and backtest them, save them. Always sandboxed, always saved switched off.',
  },
  {
    key: 'mcpAllowScriptRun',
    label: 'Switch its own scripts on and off',
    description: 'Only scripts the agent wrote. Whether an enabled script places paper or live orders is still decided by the switches on the Strategies page.',
    danger: 'An agent will be able to start strategy scripts it wrote. If strategies run with real money (Strategies page), those scripts place real orders within the script caps.',
  },
  {
    key: 'mcpAllowConfig',
    label: 'Change strategy settings',
    description: 'Entry thresholds, categories, 15m direction mode, order style and the like. Not on/off switches, not risk limits.',
  },
  {
    key: 'mcpAllowLiveSwitches',
    label: 'Engine switches, live mode & risk limits',
    description: 'Full control: turn engines on/off, switch 15m crypto / strategies / perps to live, change sizing, stop-losses and exposure limits.',
    danger: 'An agent will be able to turn trading engines on, switch them to live, and loosen your risk limits — without asking you per change. Every change is logged and pushed to your phone if remote alerts are on.',
  },
];

export function LimitsPanel({ config, status: s, env, patch, onGoLive }: {
  config: Partial<TraderConfig> | null;
  status: McpStatus | null;
  /** The book the app trades in now: 'paper' or 'production'. */
  env: string;
  patch: (p: Partial<TraderConfig>) => Promise<void>;
  onGoLive: () => void;
}) {
  const [armPerm, setArmPerm] = useState<(typeof PERMS)[number] | null>(null);
  const [confirmNoApproval, setConfirmNoApproval] = useState(false);
  const mode = config?.mcpTradeMode ?? 'paper';
  return (
    <>
      <Card className="mb-4">
        <div className="flex gap-3">
          <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-krypt-warn" />
          <div className="space-y-2 text-xs leading-relaxed text-krypt-muted">
            <p className="text-sm font-medium text-white">Read this before letting an AI trade</p>
            <p>
              An agent connects to Krypt Trader on <span className="text-white">this
              computer only</span>. It must{' '}
              <span className="text-white">record a forecast before every buy</span>, and the
              order is refused unless that forecast beats the price by your minimum edge{' '}
              <span className="text-white">after Kalshi&apos;s fee</span>. It has its own
              per-order, daily and position caps on top of the terminal&apos;s, and it can
              only sell or cancel what it opened.
            </p>
            <p>
              <span className="text-white">Paper</span> fills against the real order book with
              imaginary money. <span className="text-white">Live</span> spends your balance.
              On a liquid market the price is already a strong forecast, and most AI
              &ldquo;edges&rdquo; are the model being wrong. The scoreboard under Results is the
            evidence: run paper until it says otherwise.
            </p>
            <p className="text-krypt-warn">
              Whatever the agent reads — market data, and in live mode your positions — goes
              to the AI provider behind the client (Anthropic, OpenAI, Cursor). That is how an
              agent works.
            </p>
          </div>
        </div>
      </Card>

      <Section title="Trading" description="What a connected agent may do with orders.">
        <Card>
          {mode === 'live' ? (
              <div className="flex flex-wrap items-center gap-3">
                <span className="text-sm font-medium text-krypt-loss">Live</span>
                <button type="button" onClick={onGoLive} className="krypt-btn-danger text-xs">Change live setup</button>
                <button type="button" onClick={() => void patch({ mcpTradeMode: 'paper' })} className="krypt-btn-default text-xs">Back to paper</button>
              </div>
            ) : (
              <div className="flex flex-wrap items-center gap-2">
                {(['off', 'paper'] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    aria-pressed={mode === m}
                    onClick={() => void patch({ mcpTradeMode: m })}
                    className={cls(
                      'flex-1 rounded-lg border px-3 py-2 text-sm font-medium transition',
                      mode === m
                        ? 'border-krypt-accent/60 bg-krypt-accent/10 text-white'
                        : 'border-krypt-border bg-krypt-surface2 text-krypt-muted hover:border-krypt-borderHi',
                    )}
                  >
                    {m === 'off' ? 'Read only' : 'Paper'}
                  </button>
                ))}
                <button type="button" onClick={onGoLive} className="krypt-btn-danger px-4" data-qa="golive-open-limits">Go live</button>
              </div>
            )}
            <p className="mt-2 text-xs text-krypt-muted">
            {mode === 'off' && 'Agents can read markets and record forecasts. No order tools are offered.'}
            {mode === 'paper' && 'Orders fill immediate-or-cancel against the real book, with imaginary money, and settle on the real outcome.'}
            {mode === 'live' && (
              <span className="text-krypt-loss">
                Agents set to live ({liveAgents(config).map((a) => a.name).join(', ') || 'none yet'})
                {env === 'production'
                  ? ' spend your real balance, through the same path as the desktop ticket. Every other agent trades paper.'
                  : ' would spend your real balance, but the app is in Paper, so every agent trades paper until you Go live.'}
              </span>
            )}
          </p>
          <p className="mt-1 text-xs text-krypt-dim">
            This is the master switch for all of your agents. The caps below bind them all together;
            each agent&apos;s own rules can only make them stricter for that agent.
          </p>
          {mode === 'live' && (
            <div className="mt-3">
              <Switch
                checked={config?.mcpLiveApproval !== false}
                onChange={(v) => {
                  if (v) void patch({ mcpLiveApproval: true });
                  else setConfirmNoApproval(true);
                }}
                label="Ask me before each live order"
                description="On by default. Each live order waits here (and on your phone, if remote alerts are on) until you approve it."
              />
            </div>
          )}

          <div className="mt-4 grid gap-3 md:grid-cols-3">
            <Rail label="Max per order" hint="Fees included.">
              <NumberInput prefix="$" value={config?.mcpMaxOrderUsd ?? 25} min={1}
                onChange={(v) => void patch({ mcpMaxOrderUsd: v })} />
            </Rail>
            <Rail label="Max spend per day (UTC)"
              hint={s ? `${fmtUsd(s.spentTodayUsd)} used today in ${mode}.` : undefined}>
              <NumberInput prefix="$" value={config?.mcpDailySpendUsd ?? 100} min={1}
                onChange={(v) => void patch({ mcpDailySpendUsd: v })} />
            </Rail>
            <Rail label="Max open positions">
              <NumberInput value={config?.mcpMaxPositions ?? 10} min={1} max={200}
                onChange={(v) => void patch({ mcpMaxPositions: Math.round(v) })} />
            </Rail>
            <Rail label="Minimum edge" hint="Per contract, after Kalshi's fee, vs the agent's own forecast.">
              <NumberInput suffix="¢" value={config?.mcpMinEdgeCents ?? 3} min={0} max={50}
                onChange={(v) => void patch({ mcpMinEdgeCents: v })} />
            </Rail>
            <Rail label="Daily loss stop"
              hint={s?.lossToday
                ? `Down ${fmtUsd(s.lossToday.lossUsd)} today (realised + open losses`
                  + (s.lossToday.unmarkedCostUsd ? `, incl. ${fmtUsd(s.lossToday.unmarkedCostUsd)} of positions with no bid, counted at cost` : '')
                  + '). '
                  + (s.lossToday.positionsUnreadable ? 'Your Live positions could not be read just now, so agent buys are paused until they can. ' : '')
                  + 'Buys stop at the limit; exits never do.'
                : 'Realised + open losses, per UTC day. Buys stop at the limit; exits never do.'}>
              <NumberInput prefix="$" value={config?.mcpDailyLossUsd ?? 50} min={1}
                onChange={(v) => void patch({ mcpDailyLossUsd: v })} />
            </Rail>
            <Rail label="Paper bankroll" hint="Starting cash for the one paper account the agents share with the rest of the app (also in Settings → Account).">
              <NumberInput prefix="$" value={config?.paperBankrollUsd ?? 1000} min={10}
                onChange={(v) => void patch({ paperBankrollUsd: v })} />
            </Rail>
          </div>
        </Card>
      </Section>

      <Section
        title="Permissions"
        description="Everything beyond single-market trading is a separate switch. All off by default. Reconnect your client after changing these so it sees the new tools."
      >
        <Card>
          <div className="grid gap-3 md:grid-cols-2">
            {PERMS.map((perm) => (
              <Switch
                key={perm.key}
                checked={!!config?.[perm.key]}
                onChange={(v) => {
                  if (v && perm.danger) setArmPerm(perm);
                  else void patch({ [perm.key]: v });
                }}
                label={perm.label}
                description={perm.description}
                disabled={!config?.mcpEnabled}
              />
            ))}
          </div>
          {s && (
            <p className="mt-3 text-xs text-krypt-dim">
              A connected client currently sees {s.toolCount} tools.
            </p>
          )}
          <div className="mt-4 flex gap-2 rounded-lg border border-krypt-border bg-krypt-surface2 p-3 text-xs leading-relaxed text-krypt-muted">
            <Lock className="mt-0.5 h-3.5 w-3.5 shrink-0 text-krypt-dim" />
            <div>
              <span className="text-white">Never available to an agent, whatever is switched on:</span>{' '}
              switching Paper ↔ Live or refilling the paper bankroll; your API keys, bot tokens and webhooks; its own
              permissions and caps; trusted (un-sandboxed) scripts — an agent reads text other
              people wrote, and a prompt injection that reached &ldquo;run this as trusted&rdquo;
              would be code running next to your Kalshi key; the terminal&apos;s ticket caps; and
              the data recorders its own backtests are judged on.
            </div>
          </div>
        </Card>
      </Section>
      <ConfirmDialog
        open={armPerm !== null}
        title={`Allow: ${armPerm?.label ?? ''}?`}
        danger
        confirmLabel="Allow"
        onClose={() => setArmPerm(null)}
        onConfirm={() => {
          if (armPerm) void patch({ [armPerm.key]: true });
          setArmPerm(null);
        }}
        body={
          <div className="space-y-2">
            <p>{armPerm?.danger}</p>
            <p>
              Environment right now: <span className="font-mono text-white">{env}</span>. You can
              switch this off at any time; the agent cannot switch it back on.
            </p>
          </div>
        }
      />
      <ConfirmDialog
        open={confirmNoApproval}
        title="Let agents place live orders without asking?"
        danger
        confirmLabel="Stop asking"
        onClose={() => setConfirmNoApproval(false)}
        onConfirm={() => { setConfirmNoApproval(false); void patch({ mcpLiveApproval: false }); }}
        body={
          <div className="space-y-2">
            <p>
              Connected agents and Autopilot will send live orders on the{' '}
              <span className="font-mono text-white">{env}</span> environment the moment they pass
              the rails — no approval step.
            </p>
            <p>
              The forecast gate, the per-order, daily-spend and daily-loss caps, and the terminal&apos;s
              own caps still apply. You will still be told about every order.
            </p>
          </div>
        }
      />
    </>
  );
}

function Rail({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div>
      <span className="krypt-label">{label}</span>
      {children}
      {hint && <span className="krypt-hint">{hint}</span>}
    </div>
  );
}
