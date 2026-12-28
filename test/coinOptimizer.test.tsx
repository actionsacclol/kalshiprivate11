// The optimizer used to show the number a strategy was picked on, in green, and
// save a different strategy from the one it had scored.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { CoinOptimizer, exitText, optimizedRunner, verdict } from '../src/components/CoinOptimizer';
import type { CoinOptimizeAgg, CoinOptimizeResult, Crypto15mRunner } from '../shared/types';

const agg = (over: Partial<CoinOptimizeAgg> = {}): CoinOptimizeAgg =>
  ({ n: 40, wins: 26, winRate: 0.65, netCents: 11.8, t: 2.1, pnlUsd: 4.7, evLowCents: null, evHighCents: null, ...over });
const none = agg({ n: 0, wins: 0, winRate: null, netCents: null, t: null, pnlUsd: 0 });

function result(over: Partial<CoinOptimizeResult> = {}): CoinOptimizeResult {
  return {
    coin: 'BTC', granularityH: 12, sinceDays: 30, holdoutDays: 9, strategiesSwept: 163,
    trainWindows: 160, holdoutWindows: 80, holdoutFrom: null, holdoutTo: null, luckPct: 3,
    execution: {
      crypto15m_exit_threshold: 0.4, crypto15m_stop_loss_pct: 0,
      crypto15m_take_profit_cents: 0, crypto15m_stop_slippage_cents: 0,
    },
    schedule: [
      { bucket: '00:00', start: 0, end: 12, winner: 'Momentum', train: agg(), holdout: none,
        config: { crypto15m_use_rules: true, crypto15m_entry_style: 'taker', crypto15m_order_size: 1 } as never },
      { bucket: '12:00', start: 12, end: 24, winner: null, train: null, holdout: null, config: null },
    ],
    coinWinner: null, closest: null, assembled: none, caveat: 'No held-out trades.', ...over,
  };
}

async function show(res: CoinOptimizeResult, onSaveRunner?: (r: Crypto15mRunner) => void) {
  (window as unknown as { krypt: unknown }).krypt = { turbine: { optimize: vi.fn().mockResolvedValue(res) } };
  const view = render(<CoinOptimizer onClose={() => {}} onSaveRunner={onSaveRunner} />);
  fireEvent.click(screen.getByText(/Run optimizer/));
  await screen.findByText(res.caveat);
  return view;
}
afterEach(cleanup);

describe('coin optimizer', () => {
  it('never shows the picking data as the checked result', async () => {
    const { container } = await show(result());
    expect(screen.getByText('Not checked on newer data')).toBeTruthy();
    expect(screen.getByText('Newer data: no trades')).toBeTruthy();
    expect(screen.getByText(/Picked on: \+11\.8¢/).closest('.text-krypt-win')).toBeNull();
    expect(container.querySelector('.text-krypt-win')).toBeNull();
  });

  it('calls a range that includes a loss luck', async () => {
    await show(result({ assembled: agg({ evLowCents: -3.1, evHighCents: 9 }) }));
    expect(screen.getByText('Could be luck')).toBeTruthy();
    expect(screen.getByText(/between -3\.1¢ and \+9\.0¢/)).toBeTruthy();
  });

  it('offers nothing to save when nobody was picked', async () => {
    const r = result({ closest: { ...agg(), name: 'Nearly', score: 5, holdout: none } });
    await show({ ...r, schedule: r.schedule.map((s) => ({ ...s, winner: null, config: null })) }, () => {});
    expect(screen.queryByText(/Save as/)).toBeNull();
    expect(screen.getByText(/Closest, but not picked/)).toBeTruthy();
  });

  it('saves what was scored, on paper and off', () => {
    const r = optimizedRunner(result(), 'x')!;
    expect(r).toMatchObject({ mode: 'paper', enabled: false, coins: ['BTC'] });
    expect(r.config).toEqual({
      crypto15mExitThreshold: 0.4, crypto15mStopLossPct: 0,
      crypto15mTakeProfitCents: 0, crypto15mStopSlippageCents: 0,
    });
    expect(r.schedule![0].config).toEqual({ crypto15m_use_rules: true, crypto15m_entry_style: 'taker' });
    expect(exitText(result().execution)).toBe('sells if the price drops below 40¢');
    expect(exitText({ crypto15m_exit_threshold: 0 })).toBe('no stop, holds to the end');
  });

  it('takes the engine’s verdict, not its own reading of the range', async () => {
    // A range above zero on prices recorded 25 s late is not a profit: the engine knows.
    const late = { id: 'within-data-error', tone: 'warn' } as CoinOptimizeAgg['verdict'];
    const { container } = await show(result({ assembled: agg({ evLowCents: 1.2, evHighCents: 9, verdict: late }) }));
    expect(screen.getByText('Too close to call on this data')).toBeTruthy();
    expect(screen.queryByText('Also made money on newer data')).toBeNull();
    expect(container.querySelector('.text-krypt-win')).toBeNull();
    expect(verdict(agg({ evLowCents: 1.2, evHighCents: 9, verdict: { id: 'profitable' } as CoinOptimizeAgg['verdict'] }))[0])
      .toBe('Also made money on newer data');
    // No verdict sent: late prices still never read as a profit.
    expect(verdict(agg({ evLowCents: 1.2, evHighCents: 9 }), 'late-snapshots')[1]).toBe('text-krypt-warn');
    expect(verdict(agg({ evLowCents: 1.2, evHighCents: 9 }), 'recorded')[1]).toBe('text-krypt-win');
  });
});
