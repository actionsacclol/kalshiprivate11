import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import type { Crypto15mBacktest } from '@shared/types';
import { BacktestVerdict, type Verdict } from '../src/components/BacktestVerdict';

// The verdict is made in the engine (python/replay.py). These are its answers.
const verdict = (id: Verdict['id'], lo: number | null, hi: number | null, all: number | null = null): Verdict => ({
  id, title: '', reason: '', text: '', tone: id === 'profitable' ? 'good' : id === 'losing' ? 'bad' : 'warn',
  events: 40, eventsWon: 25, eventsLost: 15, lowCents: lo, highCents: hi, allFilledCents: all,
  dataErrorCents: null, dataErrorBothWays: false, data: { kind: 'recorded', orders: 726, lateOrders: 0 },
});
const show = (over: Partial<Crypto15mBacktest> & { verdict?: Verdict }) =>
  renderToStaticMarkup(<BacktestVerdict res={{ n: 413, ...over } as Crypto15mBacktest} />);
const fills = { orders: 726, unfilled: 313, stopLoss: 53, takeProfit: 0, blind: 2, allFilledCents: 2.38 };

describe('BacktestVerdict', () => {
  it('calls a range that spans zero luck, and shows both fill assumptions', () => {
    const html = show({ fills, verdict: verdict('could-be-luck', -4.74, 0.73, 2.38) });
    expect(html).toContain('Could be luck');
    expect(html).toContain('between -4.7¢ and +0.7¢');
    expect(html).toContain('726 orders placed, 413 filled, 53 stopped out.');
    expect(html).toContain('the edge would be +2.4¢');
  });

  it('gives the verdict the engine gave', () => {
    expect(show({ verdict: verdict('losing', -5, -1, -0.5) })).toContain('Losing in this data');
    expect(show({ verdict: verdict('depends-on-fills', -5, -1, 1.4) })).toContain('Depends on your fills');
    expect(show({ verdict: verdict('profitable', 1, 5) })).toContain('Profitable in this data');
  });

  it('never invents a range, and says nothing about zero trades', () => {
    expect(show({ verdict: verdict('too-few', null, null) })).toContain('Not enough data to judge');
    expect(show({ n: 0, verdict: verdict('no-trades', null, null) })).toBe('');
  });
});
