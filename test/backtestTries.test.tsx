// @vitest-environment jsdom
// A script test counts the versions tried on the same data and holds the newest
// third of it back (python/backtest_tries.py). The screen says both, and the
// check on the held-back part is a click of its own.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { renderToStaticMarkup } from 'react-dom/server';
import type { Crypto15mBacktest, ScriptBacktest } from '../shared/types';
import { BacktestVerdict, type Verdict } from '../src/components/BacktestVerdict';
import { ScriptTest } from '../src/components/scripts/ScriptTest';
import { cleanScriptBacktestArgs } from '../electron/system/sanitize';

vi.mock('../src/components/HistoryCard', () => ({ HistoryCard: () => null }));

afterEach(cleanup);

const verdict = (id: Verdict['id'], over: Partial<Verdict> = {}): Verdict => ({
  id, title: 'engine title', reason: 'engine reason', text: '',
  tone: id === 'profitable' ? 'good' : id === 'losing' ? 'bad' : 'warn',
  events: 64, eventsWon: 40, eventsLost: 24, lowCents: 0.4, highCents: 2.1, allFilledCents: null,
  dataErrorCents: null, dataErrorBothWays: false, data: { kind: 'recorded', orders: 64, lateOrders: 0 }, ...over,
});
const result = (over: Record<string, unknown> = {}): ScriptBacktest => ({
  n: 64, wins: 40, winRate: 0.625, netEvCentsPerContract: 1.2, evLowCents: 0.4, evHighCents: 2.1,
  totalPnlUsd: 19.2, maxDrawdownUsd: -4.5, contracts: 1, windowsScanned: 448, byAsset: {},
  equity: [], byHourUtc: [], byDay: [], trades: [], caveats: [], verdict: verdict('could-be-luck'),
  ...over,
} as unknown as ScriptBacktest);
const html = (res: Crypto15mBacktest) => renderToStaticMarkup(<BacktestVerdict res={res} />);
const CODE = 'def decide(ctx):\n    return None\n';
const HELD = {
  available: true, shown: false, quarterHours: 32, from: '2026-12-20T04:00:00Z', to: '2026-12-25T12:00:00Z',
  workQuarterHours: 64, looks: 0,
};

describe('the verdict says how many versions were tried', () => {
  it('says why a range above zero is still luck', () => {
    const out = html(result({ verdict: verdict('could-be-luck', { tries: 20, triesLowCents: -0.6, triesHeld: false }) }));
    expect(out).toContain('Could be luck');
    expect(out).toContain('between +0.4¢ and +2.1¢');
    expect(out).toContain('20 versions of a script have been tested on this data, and the best of many tries looks better than it is.');
    expect(out).toContain('the range starts at -0.6¢, which is not enough to call it a profit.');
  });

  it('says a profit held when the tries were allowed for', () => {
    const out = html(result({ verdict: verdict('profitable', { tries: 6, triesLowCents: 0.1, triesHeld: true }) }));
    expect(out).toContain('Profitable in this data');
    expect(out).toContain('6 versions of a script have been tested on this data. Allowing for that many tries the range still starts above zero, at +0.1¢.');
  });

  it('gives the count alone where there is no range to widen, and nothing for one try', () => {
    const few = html(result({ verdict: verdict('too-few', { lowCents: null, highCents: null, tries: 9, triesLowCents: null }) }));
    expect(few).toContain('9 versions of a script have been tested on this data. Each new version makes a good result more likely to be luck.');
    for (const v of [verdict('profitable', { tries: 1, triesLowCents: null }), verdict('profitable'), verdict('profitable', { tries: null })]) {
      expect(html(result({ verdict: v }))).not.toContain('versions of a script');
    }
    // A losing range is not rescued or worsened by the count: it is only told.
    // A range above zero that something else spoke against (the data's own error):
    // the engine says the tries did not decide, so the count alone is told.
    const other = html(result({ verdict: verdict('within-data-error', { tries: 7, triesLowCents: 0.2, triesHeld: null }) }));
    expect(other).toContain('7 versions of a script have been tested on this data. Each new version');
    const losing = html(result({ verdict: verdict('losing', { lowCents: -3, highCents: -1, tries: 4, triesLowCents: null }) }));
    expect(losing).toContain('4 versions of a script have been tested on this data. Each new version');
  });
});

describe('the held-back part of the data', () => {
  const show = (res: ScriptBacktest, more: Record<string, unknown> = {}) =>
    render(<ScriptTest res={res} busy={false} code={CODE} days={30} config={() => ({})} onDownloaded={() => {}} {...more} />);

  it('says what was held back and checks it only on a click', () => {
    const onHeldBack = vi.fn();
    show(result({ heldBack: HELD }), { onHeldBack });
    expect(screen.getByText('Held-back data')).toBeTruthy();
    expect(document.body.textContent).toContain('The test above ran on the older 64 quarter-hours. The newest 32 (2026-12-20 to 2026-12-25) were held back and not read.');
    expect(onHeldBack).not.toHaveBeenCalled();
    // Two presses: only the first look at this data is a clean one.
    fireEvent.click(screen.getByRole('button', { name: 'Check on held-back data' }));
    expect(onHeldBack).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain('Only the first look at this data is a clean one.');
    fireEvent.click(screen.getByRole('button', { name: 'Yes, check it now' }));
    expect(onHeldBack).toHaveBeenCalledTimes(1);
  });

  it('shows the held-back result with its own verdict, and no second button', () => {
    const held = result({
      n: 30, windowsScanned: 224, totalPnlUsd: -2.5, netEvCentsPerContract: -0.8, part: 'held',
      heldBack: { ...HELD, shown: true, looks: 1 },
      verdict: verdict('losing', { lowCents: -2.2, highCents: -0.1, events: 30, eventsWon: 11, eventsLost: 19, heldBack: true }),
    });
    show(result({ heldBack: HELD, verdict: verdict('profitable') }), { held, onHeldBack: () => {} });
    expect(screen.queryByRole('button', { name: 'Check on held-back data' })).toBeNull();
    const text = document.body.textContent ?? '';
    expect(text).toContain('Profitable in this data');
    expect(text).toContain('Losing in this data');
    expect(text).toContain('30 separate events: 11 made money, 19 did not.');
    expect(text).toContain('224 markets');
    // One look is what the part is for: no warning yet.
    expect(text).not.toContain('versions have been checked on this held-back part');
  });

  it('warns once the held-back part has been checked more than once', () => {
    show(result({ heldBack: { ...HELD, looks: 4 } }), { onHeldBack: () => {} });
    expect(document.body.textContent).toContain('4 versions have been checked on this held-back part. After the first, it is no longer data nobody tuned on.');
    // It can still be checked: the count is the cost, not a lock.
    expect(screen.getByRole('button', { name: 'Check on held-back data' })).toBeTruthy();
  });

  it('says so when there was too little data to hold any back', () => {
    show(result({ heldBack: { available: false, shown: false, quarterHours: 0, haveQuarterHours: 60, needQuarterHours: 90 } }));
    expect(document.body.textContent).toContain('No data was held back: this period has 60 quarter-hours and holding back the newest third needs 90.');
    expect(screen.queryByText('Held-back data')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Check on held-back data' })).toBeNull();
  });

  it('shows nothing of it for a result that has none, or a script that failed', () => {
    show(result());
    expect(screen.queryByText('Held-back data')).toBeNull();
    cleanup();
    show(result({ heldBack: HELD, scriptError: 'NameError' }));
    expect(screen.queryByText('Held-back data')).toBeNull();
  });

  it('shows the button as busy while the check runs', () => {
    show(result({ heldBack: HELD }), { onHeldBack: () => {}, heldBusy: true });
    const button = screen.getByRole('button', { name: 'Checking…' }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });
});

describe('what the window may ask of a script test', () => {
  const KEYS = new Set(['crypto15mOrderSize']);

  it('passes the held-back check only as a literal true', () => {
    expect(cleanScriptBacktestArgs({ id: 'abc', heldBack: true }, KEYS)).toEqual({ sinceDays: 60, id: 'abc', heldBack: true });
    for (const v of ['true', 1, {}, false, null]) {
      expect(cleanScriptBacktestArgs({ id: 'abc', heldBack: v }, KEYS)).toEqual({ sinceDays: 60, id: 'abc' });
    }
  });

  it('cannot say whose try it is', () => {
    // The backend counts a window's test as the user's; an agent's is tagged by the agent tool.
    expect(cleanScriptBacktestArgs({ id: 'abc', by: 'mcp:sam', source: 'history' }, KEYS)).toEqual({ sinceDays: 60, id: 'abc' });
  });
});
