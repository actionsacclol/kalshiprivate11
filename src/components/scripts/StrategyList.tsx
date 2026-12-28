import type { ReactNode } from 'react';
import { Code2, FlaskConical, ShieldAlert } from 'lucide-react';
import type { ScriptExample, UserScript } from '@shared/types';
import { cls, fmtUsd } from '../../utils/format';
import { Section } from '../common';
import { Toggle } from './RunCard';

const GROUPS: { id: ScriptExample['group']; title: string; description: string }[] = [
  {
    id: 'crypto15m',
    title: '15-minute crypto',
    description: 'Will Bitcoin, Ethereum and others be higher or lower in a few minutes? The first test offers to download past prices; after that a test takes seconds.',
  },
  {
    id: 'signals',
    title: 'Sports, politics and the rest',
    description: 'These follow big trades and sudden price moves the app sees. The app has to run for a while before there is something to test on.',
  },
  {
    id: 'app',
    title: 'Your settings',
    description: 'These never trade. They change how the built-in bot works while you are away.',
  },
];

/** What each example does, in words that are translated (the engine's are not). */
export const EXAMPLE_BLURBS: Record<string, { blurb: string }> = {
  'late-favorite': { blurb: 'Buys the favorite in the last 3 minutes, when it costs 80 to 95¢.' },
  'early-underdog': { blurb: 'Buys the cheap side early, while the price still has time to turn around.' },
  momentum: { blurb: 'Buys the way the coin has been moving for 5 minutes, and sells if that goes wrong.' },
  'model-gap': { blurb: 'Buys a side when the app thinks it is worth at least 8¢ more than it costs.' },
  'patient-buyer': { blurb: 'Offers 4¢ less than the asking price and waits. Some orders never fill.' },
  'trailing-exit': { blurb: 'Buys a cheap side that is moving, then sells when the price falls back 12¢.' },
  'big-sports': { blurb: 'When somebody puts $5,000 or more on a game, buys the same side for $5.' },
  'news-moves': { blurb: 'Follows sudden moves in politics and economics markets for $5, once per market.' },
  'night-shift': { blurb: 'Changes how the 15-minute bot picks sides when prices are wild, and switches one signal type off at night. You switch it back on.' },
};

/** Where the page opens: your own strategies first, then ones to start from. */
export function StrategyList({ scripts, examples, busy, onOpen, onEnable, onUse }: {
  scripts: UserScript[];
  examples: ScriptExample[] | null;
  busy: boolean;
  onOpen: (id: string) => void;
  onEnable: (s: UserScript, on: boolean) => void;
  onUse: (ex: ScriptExample) => void;
}) {
  return (
    <>
      {scripts.length > 0 && (
        <Section title="Your strategies">
          <ul className="krypt-flat divide-y divide-krypt-border">
            {scripts.map((s) => (
              <li key={s.id} className="flex items-center gap-4 px-4 py-3">
                <Toggle label={s.name} checked={s.enabled} onChange={(v) => onEnable(s, v)} />
                <button onClick={() => onOpen(s.id)} className="group min-w-0 flex-1 text-left">
                  <div className="flex items-center gap-2 text-sm text-white group-hover:text-krypt-accent">
                    <span className="truncate">{s.name}</span>
                    {s.trusted && <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-krypt-warn" />}
                  </div>
                  <div className={cls('truncate text-xs', s.lastError ? 'text-krypt-loss' : 'text-krypt-dim')}>
                    {s.lastError || s.description}
                  </div>
                </button>
                <Record s={s} />
                <button onClick={() => onOpen(s.id)} className="krypt-btn-default text-xs">Open</button>
              </li>
            ))}
          </ul>
        </Section>
      )}

      <Section
        title="Starter examples"
        description="Each one teaches a single idea. None is proven to make money: test it, change it, and run it on paper first."
      >
        {examples === null && <p className="text-xs text-krypt-dim">They appear once the engine is running.</p>}
        {examples && GROUPS.map((g) => (
          <Group key={g.id} title={g.title} description={g.description}>
            {examples.filter((e) => e.group === g.id).map((e) => (
              <Example key={e.id} ex={e} mine={scripts.find((s) => s.code.trim() === e.code.trim())}
                busy={busy} onUse={() => onUse(e)} onOpen={onOpen} />
            ))}
          </Group>
        ))}
      </Section>
    </>
  );
}

function Group({ title, description, children }: { title: string; description: string; children: ReactNode }) {
  return (
    <div className="mb-6">
      <h4 className="text-sm font-medium text-white">{title}</h4>
      <p className="mt-0.5 max-w-3xl text-xs text-krypt-dim">{description}</p>
      <div className="mt-3 grid items-start gap-3 md:grid-cols-2 xl:grid-cols-3">{children}</div>
    </div>
  );
}

function Example({ ex, mine, busy, onUse, onOpen }: {
  ex: ScriptExample; mine?: UserScript; busy: boolean; onUse: () => void; onOpen: (id: string) => void;
}) {
  const text = EXAMPLE_BLURBS[ex.id]?.blurb ?? ex.description;
  return (
    <div className="krypt-flat flex flex-col p-4">
      <div className="text-sm font-medium text-white">{ex.name}</div>
      <p className="mt-1 flex-1 text-xs leading-relaxed text-krypt-muted">{text}</p>
      <details className="mt-3 text-xs">
        <summary className="inline-flex cursor-pointer select-none items-center gap-1.5 text-krypt-dim hover:text-white">
          <Code2 className="h-3.5 w-3.5" /> See the script
        </summary>
        <pre className="mt-2 max-h-64 overflow-auto rounded-lg bg-krypt-void/60 p-3 font-mono text-xs leading-relaxed text-krypt-muted">{ex.code}</pre>
      </details>
      <div className="mt-3">
        {mine ? (
          <button onClick={() => onOpen(mine.id)} className="krypt-btn-default text-xs">Open yours</button>
        ) : (
          <button onClick={onUse} disabled={busy} className="krypt-btn-default text-xs">
            <FlaskConical className="h-3.5 w-3.5" /> {ex.group === 'app' ? 'Use it' : 'Use and test it'}
          </button>
        )}
      </div>
    </div>
  );
}

function Record({ s }: { s: UserScript }) {
  if (!s.stats) return null;
  return (
    <span className="shrink-0 font-mono text-xs text-krypt-dim">
      {s.stats.wins}W/{s.stats.losses}L{' '}
      <span className={s.stats.pnlUsd >= 0 ? 'text-krypt-win' : 'text-krypt-loss'}>
        {fmtUsd(s.stats.pnlUsd, { sign: true })}
      </span>
    </span>
  );
}
