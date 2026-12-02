import { act, render, screen, within } from '@testing-library/react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import type { PerpsMarketRow, PerpsMarketsView } from '@shared/types';

/**
 * The Perps page's market browser and positions & risk panel. A price nobody
 * quotes arrives as null and must render as a dash (invariant 1); Paper must
 * say in words that it has no perps book instead of showing zeros.
 */

const app = vi.hoisted(() => ({ value: { config: { accountMode: 'paper' } } as Record<string, unknown> }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => app.value }));

import { MarketsCard, PerpsPage, RiskCard, filterRows, sortRows } from '../src/pages/Perps';

const row = (over: Partial<PerpsMarketRow>): PerpsMarketRow => ({
  ticker: 'KXBTCPERP', title: '0.0001 BTC', assetClass: 'Crypto', status: 'active', active: true,
  sessionOpen: null, last: 5.9622, bid: 5.9621, ask: 5.9624, mid: 5.96225, indexPrice: 5.9612,
  indexAtMs: 1, indexPerUnit: 59612, markPrice: 5.9628, markAtMs: 1, liquidationMark: 5.962,
  basisBps: 1.8, contractSize: 0.0001, tickSize: 0.0001, minQty: 1, volume24hUsd: 365_800_000,
  openInterestUsd: 14_100_000, takerLongShare: 0.49, leverageLong: 6.8, leverageShort: 6.3,
  fundingRateBps: 0, fundingTime: '2026-12-02T13:00:00Z', fundingCapPct: 2, ...over,
});

const AUD = row({
  ticker: 'KXAUDUSDPERP', title: 'AUD/USD FX', assetClass: 'FX', status: 'inactive', active: false,
  last: null, bid: null, ask: null, mid: null, basisBps: null, volume24hUsd: null, openInterestUsd: null,
  leverageLong: null, leverageShort: null, fundingRateBps: null, fundingTime: null, indexPerUnit: 0.6644,
});

function stub(markets: PerpsMarketsView | null, risk: unknown) {
  (window as any).krypt = {
    perps: {
      markets: vi.fn().mockResolvedValue(markets),
      risk: vi.fn().mockResolvedValue(risk),
      status: vi.fn().mockResolvedValue(null),
      farmFlatten: vi.fn(),
    },
    config: { update: vi.fn() },
  };
}

beforeAll(() => {
  // jsdom has no layout or canvas; the page shell's glass parts only need these to exist.
  (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  };
  HTMLCanvasElement.prototype.getContext = (() => null) as never;
});

afterEach(() => { delete (window as any).krypt; app.value = { config: { accountMode: 'paper' } }; });

describe('Perps market browser', () => {
  it('shows a dash for every price nobody is quoting, never $0', async () => {
    stub({ asOf: 1, stale: false, fundingAsOf: 1, rows: [row({}), AUD] }, null);
    await act(async () => { render(<MarketsCard />); });
    // Inactive markets are hidden by default; show them.
    await act(async () => { screen.getByLabelText('Trading now only').click(); });
    const table = screen.getByTestId('perps-markets-table');
    const aud = within(table).getByText('AUD/USD FX').closest('tr')!;
    expect(aud.textContent).toContain('—');
    expect(aud.textContent).not.toMatch(/\$0\.0000|\$0(?!\.6)/);
    // A finalized 0 funding rate is real and shows as a number.
    const btc = within(table).getByText('0.0001 BTC').closest('tr')!;
    expect(btc.textContent).toContain('0.00 bp');
  });

  it('active-only hides markets that are not trading', async () => {
    stub({ asOf: 1, stale: false, fundingAsOf: 1, rows: [row({}), AUD] }, null);
    await act(async () => { render(<MarketsCard />); });
    expect(screen.queryByText('AUD/USD FX')).toBeNull();
  });

  it('sorts dashes last in either direction', () => {
    const rows = [row({ ticker: 'A', volume24hUsd: null }), row({ ticker: 'B', volume24hUsd: 5 }), row({ ticker: 'C', volume24hUsd: 9 })];
    expect(sortRows(rows, 'volume24hUsd', -1).map((r) => r.ticker)).toEqual(['C', 'B', 'A']);
    expect(sortRows(rows, 'volume24hUsd', 1).map((r) => r.ticker)).toEqual(['B', 'C', 'A']);
    expect(filterRows(rows, { cls: 'all', search: 'b', activeOnly: true }).map((r) => r.ticker)).toEqual(['A', 'B', 'C']);
  });
});

describe('Perps positions & risk', () => {
  it('Paper: says why in words, no table of zeros', async () => {
    stub(null, { available: false, reason: 'Paper has no perps book, so there are no perps positions.' });
    await act(async () => { render(<RiskCard live={false} />); });
    expect(screen.getByTestId('perps-risk-reason').textContent).toMatch(/Paper has no perps book/);
    expect(screen.queryByTestId('perps-positions-table')).toBeNull();
  });

  it('a failed positions read is a dash and a reason', async () => {
    stub(null, {
      available: true, asOf: 1, positions: null, account: null, fundingDays: 30, liqWarnPct: 5,
      errors: { positions: 'Kalshi answered HTTP 503', risk: null, funding: null },
    });
    await act(async () => { render(<RiskCard live />); });
    expect(screen.getByTestId('perps-positions-error').textContent).toMatch(/HTTP 503/);
  });

  it('flags a position near Kalshi’s liquidation estimate', async () => {
    stub(null, {
      available: true, asOf: 1, account: { accountLeverage: 3, totalNotionalUsd: 12, totalMaintenanceUsd: 2 },
      fundingDays: 30, liqWarnPct: 5, errors: { positions: null, risk: null, funding: null },
      positions: [{
        ticker: 'KXETHPERP', subaccount: 0, side: 'short', contracts: 4, entryPrice: 3, markPrice: 3,
        unrealizedPnlUsd: 0, feesUsd: 0.01, isPortfolio: false, marginUsedUsd: null, roePct: null,
        notionalUsd: 12, maintenanceMarginUsd: null, leverage: null, liquidationPrice: 3.06,
        liqDistancePct: 2, liqDistanceUsd: 0.24, nearLiquidation: true, funding30dUsd: null,
      }],
    });
    await act(async () => { render(<RiskCard live />); });
    expect(screen.getByTestId('perps-liq-warning')).toBeTruthy();
    const tr = within(screen.getByTestId('perps-positions-table')).getByText('KXETHPERP').closest('tr')!;
    expect(tr.textContent).toContain('—');                 // null margin, leverage and funding
  });
});

describe('Perps page in Paper', () => {
  it('says what works (market data) and what does not', async () => {
    stub({ asOf: 1, stale: false, fundingAsOf: 1, rows: [] }, { available: false, reason: 'Paper has no perps book.' });
    await act(async () => { render(<PerpsPage />); });
    expect(screen.getByTestId('perps-paper-note').textContent).toMatch(/market list below is\s+real/);
    expect(screen.queryByText(/needs API keys/)).toBeNull();
  });
});
