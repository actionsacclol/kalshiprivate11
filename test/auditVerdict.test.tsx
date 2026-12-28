// @vitest-environment jsdom
// The verdict on a backtest is made once, in the engine. The screen used to work
// out its own from the range, so an AI agent and the user could be told two
// different things, and totals were green on results that "could be luck".
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { renderToStaticMarkup } from 'react-dom/server';
import type { Crypto15mBacktest, RealitySummary, ScriptBacktest } from '@shared/types';
import { BacktestVerdict, edgeTone, type Verdict } from '../src/components/BacktestVerdict';
import { BacktestPanel } from '../src/components/BacktestPanel';
import { RealityCheckCard } from '../src/components/RealityCheckCard';
import { ScriptTest } from '../src/components/scripts/ScriptTest';
import { BacktestPage } from '../src/pages/Backtest';

vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => ({ config: { accountMode: 'paper' }, state: { customProfiles: [] } }) }));
vi.mock('../src/components/HistoryCard', () => ({ HistoryCard: () => null }));
vi.mock('../src/components/OrderSpeedCard', () => ({ OrderSpeedCard: () => null }));

// The page's glass switches and charts measure themselves; jsdom has no ResizeObserver.
(globalThis as { ResizeObserver?: unknown }).ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} };

afterEach(cleanup);

const verdict = (id: Verdict['id'], over: Partial<Verdict> = {}): Verdict => ({
  id, title: 'engine title', reason: 'engine reason', text: '',
  tone: id === 'profitable' ? 'good' : id === 'losing' ? 'bad' : 'warn',
  events: 40, eventsWon: 25, eventsLost: 15, lowCents: 0.4, highCents: 2.1, allFilledCents: null,
  dataErrorCents: null, dataErrorBothWays: false, data: { kind: 'recorded', orders: 80, lateOrders: 0 }, ...over,
});
const result = (over: Record<string, unknown> = {}): Crypto15mBacktest => ({
  n: 80, wins: 50, winRate: 0.625, netEvCentsPerContract: 1.2, evLowCents: 0.4, evHighCents: 2.1,
  totalPnlUsd: 19.2, maxDrawdownUsd: -4.5, contracts: 20, windowsScanned: 280,
  byAsset: { BTC: { n: 50, wins: 30, pnlUsd: 25 }, ETH: { n: 30, wins: 20, pnlUsd: -5.8 } },
  equity: [], byHourUtc: [], byDay: [{ day: '2026-12-21', n: 80, wins: 50, pnlUsd: 19.2 }], trades: [], caveats: [],
  ...over,
} as Crypto15mBacktest);
const html = (res: Crypto15mBacktest) => renderToStaticMarkup(<BacktestVerdict res={res} />);

describe('the verdict on the screen is the engine’s', () => {
  it('does not turn a range above zero into "Profitable" by itself', () => {
    // Downloaded minutes are about 3c off: the engine says so, the range alone does not.
    const out = html(result({ verdict: verdict('within-data-error', { dataErrorCents: 3.2, dataErrorBothWays: true, data: { kind: 'history', orders: 80, lateOrders: 0, measured: { markets: 63, lowCents: -3.2, highCents: 0.8 } } }) }));
    expect(out).toContain('Too close to call on this data');
    expect(out).not.toContain('Profitable');
    expect(out).toContain('between +0.4¢ and +2.1¢');
    expect(out).toContain('up to about 3.2¢ per contract off when checked against real trades');
    expect(out).toContain('40 separate events: 25 made money, 15 did not.');
    // The measured range as the engine has it, not a rounder "about 3¢".
    expect(out).toContain('Tested on downloaded history: one price a minute. Checked against real trades on 63 markets, results were between 3.2¢ per contract below and 0.8¢ above');
    expect(out).not.toContain('within about');
    // The same numbers without a verdict from the engine: nothing is made up here.
    expect(html(result())).toBe('');
  });

  it('says what the result was tested on', () => {
    const late = verdict('within-data-error', { dataErrorCents: 11, data: { kind: 'late-snapshots', orders: 80, lateOrders: 80 } });
    expect(html(result({ verdict: late }))).toContain('about 25 seconds late: results on them are too good');
    expect(html(result({ verdict: late }))).toContain('flatter this result by up to about 11.0¢');
    const mixed = verdict('could-be-luck', { data: { kind: 'mixed', orders: 80, lateOrders: 40 } });
    expect(html(result({ verdict: mixed }))).toContain('40 of 80 orders were tested on old recordings');
    expect(html(result({ verdict: verdict('profitable') }))).toContain('Tested on the app’s own recordings.');
    expect(html(result({ verdict: verdict('too-few', { data: { kind: 'signals', orders: 0, lateOrders: 0 } }) })))
      .toContain('Tested on signals the app saved.');
  });

  it('shows the engine’s reason when a result cannot be judged, with or without trades', () => {
    const v = verdict('cannot-judge', { reason: 'The final minute is not in downloaded history.', events: 0, eventsWon: 0, eventsLost: 0 });
    const out = html(result({ n: 0, verdict: v }));
    expect(out).toContain('Cannot be judged');
    expect(out).toContain('The final minute is not in downloaded history.');
    expect(out).not.toContain('separate events');
  });

  it('colours only what the verdict supports', () => {
    expect(edgeTone(result({ verdict: verdict('profitable') }))).toBe('good');
    expect(edgeTone(result({ verdict: verdict('losing') }))).toBe('bad');
    for (const id of ['could-be-luck', 'too-few', 'within-data-error', 'depends-on-fills', 'cannot-judge', 'no-trades'] as const) {
      expect(edgeTone(result({ verdict: verdict(id) }))).toBeUndefined();
    }
    // A range above zero is not enough without the verdict.
    expect(edgeTone(result())).toBeUndefined();
  });
});

const stat = (label: string) => screen.getByText(label).nextElementSibling as HTMLElement;

describe('orders assumed to fill whole', () => {
  it('says so, and that a profit is not proven when it is most of them', () => {
    const most = html(result({ verdict: verdict('depends-on-fills', { sizeAssumed: true, sizeAssumedOrders: 70, filledOrders: 80 }) }));
    expect(most).toContain('Depends on your fills');
    expect(most).toContain('70 of 80 filled orders were for more than one contract');
    expect(most).toContain('not proven for that order size');
    const some = html(result({ verdict: verdict('profitable', { sizeAssumed: false, sizeAssumedOrders: 12, filledOrders: 80 }) }));
    expect(some).toContain('12 of 80 filled orders');
    expect(some).not.toContain('not proven');
    expect(html(result({ verdict: verdict('profitable') }))).not.toContain('more than one contract');
  });

  it('names orders in markets with only saved snapshots', () => {
    const out = html(result({ verdict: verdict('could-be-luck', { data: { kind: 'recorded', orders: 80, lateOrders: 0, bareOrders: 30 } }) }));
    expect(out).toContain('30 of 80 orders are in markets with only saved snapshots');
  });
});

describe('the 15m page’s own test panel', () => {
  const show = async (res: Crypto15mBacktest) => {
    (window as unknown as { krypt: unknown }).krypt = { crypto15m: { backtest: vi.fn().mockResolvedValue(res) } };
    const view = render(<BacktestPanel />);
    fireEvent.click(screen.getByText('Run backtest'));
    await screen.findByText('Max drawdown');
    return view.container;
  };

  it('does not colour a total the verdict calls luck, nor the coins', async () => {
    const box = await show(result({ verdict: verdict('could-be-luck') }));
    expect(box.querySelector('.text-krypt-win')).toBeNull();
    expect(screen.getByText('-$4.50').className).toContain('text-krypt-loss');   // a drawdown is a loss
    cleanup();
    const good = await show(result({ verdict: verdict('profitable') }));
    expect(good.querySelectorAll('.text-krypt-win').length).toBeGreaterThan(0);
  });

  it('shows dashes, not a green $0.00, when nothing traded', async () => {
    const box = await show(result({ n: 0, wins: 0, winRate: null, netEvCentsPerContract: null, totalPnlUsd: 0, maxDrawdownUsd: 0, byAsset: {}, verdict: verdict('no-trades') }));
    expect(box.querySelector('.text-krypt-win')).toBeNull();
    expect(box.querySelector('.text-krypt-loss')).toBeNull();
    expect(screen.queryByText(/\$0\.00/)).toBeNull();
  });
});

describe('a script result', () => {
  const show = (res: ScriptBacktest, code = 'def decide(ctx):\n    return None\n') =>
    render(<ScriptTest res={res} busy={false} code={code} days={30} config={() => ({})} onDownloaded={() => {}} />);

  it('keeps a total that could be luck white, coins too', () => {
    show(result({ verdict: verdict('could-be-luck') }) as ScriptBacktest);
    expect(stat('Total P&L').textContent).toBe('+$19.20');
    expect(stat('Total P&L').className).toContain('text-white');
    expect(document.querySelector('.text-krypt-win')).toBeNull();
    expect(document.querySelector('.text-krypt-loss')).toBeNull();
  });

  it('is green only on a verdict of profit', () => {
    show(result({ verdict: verdict('profitable') }) as ScriptBacktest);
    expect(stat('Total P&L').className).toContain('text-krypt-win');
    expect(stat('Edge / contract').className).toContain('text-krypt-win');
  });

  it('shows a dash for signal totals over no follows, and the follows still open', () => {
    const none = result({ n: 0, wins: 0, winRate: null, netEvCentsPerContract: null, totalPnlUsd: 0, byAsset: {}, windowsScanned: 78, stillOpen: 2, verdict: verdict('no-trades') });
    show({ ...result({ n: 0, byAsset: {}, verdict: verdict('no-trades') }), signalResult: none } as ScriptBacktest,
      'def decide_signal(s):\n    return True\n');
    expect(stat('Total P&L').textContent).toBe('—');
    expect(stat('Total P&L').className).toContain('text-white');
    expect(screen.getByText('78 signals scanned, 2 still open')).toBeTruthy();
  });
});

describe('the Backtest page', () => {
  async function run(res: Crypto15mBacktest) {
    (window as any).krypt = {
      trading: { collection: async () => null },
      crypto15m: { backtest: async () => res, realityCheck: async () => null },
    };
    render(<BacktestPage />);
    fireEvent.click(screen.getByText('Run backtest'));
    await waitFor(() => expect(screen.getByText('Trades')).toBeTruthy());
  }

  it('shows dashes and no colour for a run with no trades', async () => {
    await run(result({ n: 0, wins: 0, winRate: null, netEvCentsPerContract: null, totalPnlUsd: 0, maxDrawdownUsd: 0, byAsset: {}, byDay: [], verdict: verdict('no-trades') }));
    for (const label of ['Win rate', 'Edge / contract', 'Total P&L', 'Max drawdown', 'Days traded']) {
      expect(stat(label).textContent).toBe('—');
      expect(stat(label).className).toContain('text-white');
    }
    expect(screen.getByText(/loosen the entry gates/)).toBeTruthy();
  });

  it('says why when the data cannot test the settings, instead of "loosen the gates"', async () => {
    const v = verdict('cannot-judge', { reason: 'The final minute is not in downloaded history.', events: 0, eventsWon: 0, eventsLost: 0 });
    await run(result({ n: 0, wins: 0, winRate: null, netEvCentsPerContract: null, totalPnlUsd: 0, maxDrawdownUsd: 0, byAsset: {}, byDay: [], verdict: v }));
    expect(screen.getByText('Cannot be judged')).toBeTruthy();
    expect(screen.getByText('The final minute is not in downloaded history.')).toBeTruthy();
    expect(screen.queryByText(/loosen the entry gates/)).toBeNull();
  });

  it('keeps a positive total white until the verdict is profit', async () => {
    await run(result({ verdict: verdict('could-be-luck') }));
    expect(stat('Total P&L').textContent).toBe('+$19.20');
    expect(stat('Total P&L').className).toContain('text-white');
    expect(stat('Max drawdown').className).toContain('text-krypt-loss');
    expect(screen.getByText('Could be luck')).toBeTruthy();
    // Per-coin totals have no evidence test of their own.
    expect(screen.getByText('+$25.00').className).toContain('text-white');
    expect(screen.getByText('-$5.80').className).toContain('text-white');
  });
});

describe('the reality check', () => {
  const none: RealitySummary = {
    orders: 0, checked: 0, detailed: 0, sameFill: 0, onlyReal: 0, onlyTest: 0, bothFilled: 0,
    sameExit: 0, entryGapCents: null, realPnlUsd: null, testPnlUsd: null, tooGoodCents: null, rows: [],
  };
  async function check(live: Record<string, unknown>) {
    (window as any).krypt = {
      crypto15m: { realityCheck: async () => ({ sinceDays: 30, ranAt: 1, live: { ...none, ...live }, paper: none }) },
    };
    render(<RealityCheckCard days={30} />);
    fireEvent.click(screen.getByText('Check my orders'));
    await waitFor(() => expect(screen.getByText(/orders checked/)).toBeTruthy());
  }
  // 40 orders: 15 filled only in the backtest, 15 only for real. The average gap is zero.
  const cancelling = {
    orders: 40, checked: 40, sameFill: 10, onlyTest: 15, onlyReal: 15, bothFilled: 10, sameExit: 10,
    realPnlUsd: 25, testPnlUsd: 25, tooGoodCents: 0, gapPerTradedCents: 0, typicalGapCents: 7.5,
  };

  it('does not call errors that cancel a match', async () => {
    await check({ ...cancelling, verdict: { id: 'fills-differ', tone: 'warn', needOrders: 30 } });
    const title = screen.getByText('Backtests fill different orders than you got');
    expect(title.className).toContain('text-krypt-warn');
    expect(screen.queryByText('Backtests match your results')).toBeNull();
    expect(screen.getByText(/disagree on which orders filled/)).toBeTruthy();
    expect(document.querySelector('.text-krypt-win')).toBeNull();
  });

  it('says how many filled when 100 were checked and 5 traded', async () => {
    await check({ ...cancelling, orders: 100, checked: 100, filled: 5, gapPerTradedCents: 0.1,
      verdict: { id: 'too-few', tone: 'warn', needOrders: 30 } });
    expect(screen.getByText('Too few orders to judge')).toBeTruthy();
    expect(screen.getByText(/100 orders were checked, but only 5 of them filled/)).toBeTruthy();
    expect(screen.queryByText(/30 orders or more give a fair average/)).toBeNull();
  });

  it('gives no headline of its own when the engine gave none', async () => {
    await check(cancelling);
    expect(screen.queryByText('Backtests match your results')).toBeNull();
  });

  it('is green only for the engine’s match, and tells the gap per contract traded', async () => {
    await check({ ...cancelling, sameFill: 40, onlyTest: 0, onlyReal: 0, bothFilled: 40, sameExit: 40, testPnlUsd: 25.4,
      gapPerTradedCents: 0.1, typicalGapCents: 0.3, verdict: { id: 'match', tone: 'good', needOrders: 30 } });
    expect(screen.getByText('Backtests match your results').className).toContain('text-krypt-win');
    expect(screen.getByText(/\+0\.1¢ per contract traded more than you got/)).toBeTruthy();
    expect(screen.getByText(/A typical order is within 0\.3¢ per contract/)).toBeTruthy();
  });

  it('names an order-by-order gap behind a total that agrees', async () => {
    await check({ ...cancelling, sameFill: 40, onlyTest: 0, onlyReal: 0, bothFilled: 40, sameExit: 40,
      typicalGapCents: 5, verdict: { id: 'orders-differ', tone: 'warn', needOrders: 30 } });
    expect(screen.getByText('Backtests are off order by order')).toBeTruthy();
    expect(screen.getByText(/errors cancel: a typical order is 5\.0¢ per contract off/)).toBeTruthy();
  });
});
