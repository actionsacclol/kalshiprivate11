// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { RealitySummary } from '@shared/types';
import { RealityCheckCard } from '../src/components/RealityCheckCard';

const none: RealitySummary = {
  orders: 0, checked: 0, detailed: 0, sameFill: 0, onlyReal: 0, onlyTest: 0, bothFilled: 0,
  sameExit: 0, entryGapCents: null, realPnlUsd: null, testPnlUsd: null, tooGoodCents: null, rows: [],
};

async function check(live: Partial<RealitySummary>) {
  (window as any).krypt = {
    crypto15m: { realityCheck: async () => ({ sinceDays: 30, ranAt: 1, live: { ...none, ...live }, paper: none }) },
  };
  render(<RealityCheckCard days={30} />);
  fireEvent.click(screen.getByText('Check my orders'));
  await waitFor(() => expect(screen.getByText('Check my orders')).toBeTruthy());
}

afterEach(cleanup);

describe('RealityCheckCard', () => {
  it('says there is nothing yet instead of showing zeros', async () => {
    await check({});
    expect(screen.getByText(/No finished 15m orders/)).toBeTruthy();
    expect(screen.queryByText(/\$0\.00/)).toBeNull();
  });

  it('never calls unchecked orders a match', async () => {
    await check({ orders: 12 });
    expect(screen.getByText(/None of these 12 orders can be checked/)).toBeTruthy();
  });

  it('judges only a fair number of orders', async () => {
    // The verdict comes from the engine (reality_check._verdict); the card draws it.
    const some = { orders: 50, checked: 29, sameFill: 20, realPnlUsd: -2, testPnlUsd: 3, tooGoodCents: 17.2, gapPerTradedCents: 17.2 };
    await check({ ...some, verdict: { id: 'too-few', tone: 'warn', needOrders: 30 } } as Partial<RealitySummary>);
    expect(screen.getByText('Too few orders to judge')).toBeTruthy();
    expect(screen.getByText(/30 orders or more give a fair average/)).toBeTruthy();
    cleanup();
    await check({ ...some, checked: 30, verdict: { id: 'better', tone: 'bad', needOrders: 30 } } as Partial<RealitySummary>);
    expect(screen.getByText('Backtests look better than your results')).toBeTruthy();
    expect(screen.getByText(/\+17\.2¢ per contract traded more than you got/)).toBeTruthy();
  });
});
