import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it, vi } from 'vitest';

/**
 * Fourth audit round, outside data, the renderer's half: the 15m page says
 * where its coin price comes from, and names no source the app no longer asks.
 */

vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => ({ config: null }) }));

import { spotIsCoinbaseTrade } from '../src/pages/Crypto15m';

const page = readFileSync(path.resolve(__dirname, '../src/pages/Crypto15m.tsx'), 'utf8');
const privacy = readFileSync(path.resolve(__dirname, '../src/pages/Privacy.tsx'), 'utf8');

describe('the 15m page names its coin price', () => {
  // FAILED before: there was no such line. In Paper the "Spot" on every card
  // is Coinbase's last trade, 2 to 5 bp from the settlement average for XRP
  // and BNB when measured, and the page gave it as the price the market
  // settles on by saying nothing.
  it('says so whenever the prices are Coinbase’s and not Kalshi’s index', () => {
    // Paper: no signed socket, so never "kalshi-cf".
    expect(spotIsCoinbaseTrade('coinbase-ws+coinbase')).toBe(true);
    expect(spotIsCoinbaseTrade('coinbase-ws')).toBe(true);
    expect(spotIsCoinbaseTrade('coinbase')).toBe(true);
    expect(spotIsCoinbaseTrade('coinbase (stale)')).toBe(true);
    expect(page).toContain("Spot is Coinbase's price, not the index Kalshi settles these markets on.");
  });

  // The price can now be moved onto Kalshi's index by the measured gap
  // (python/kalshi_index.py). The note says so when a coin was, and still
  // says it is not the index; the reads have their own switch, on by default.
  it('says when a coin was moved by the measured gap, and has a switch for the reads', () => {
    expect(page).toContain("a.spotSource ?? '').endsWith('+index')");
    expect(page).toContain('It is still not the index itself: close to the strike they can disagree.');
    expect(page).toContain('checked={config?.crypto15mIndexReads ?? true}');
    expect(page).toContain('Each read is about 160 KB, at most 150 MB a day.');
  });

  // Picked from the dropdown, "Contrarian fade" kept the 40c stop: the cheap
  // side (2 to 10c) was under it the moment it filled and was sold straight back.
  it('sets the price stop to 0 when Contrarian fade is picked', () => {
    expect(page).toContain("...(v === 'contrarian' ? { crypto15mExitThreshold: 0 } : {}),");
    expect(page).toContain('A position bought at or under this price is not sold by it.');
  });

  it('says nothing of Coinbase when the index itself is the price, or no price is known', () => {
    expect(spotIsCoinbaseTrade('kalshi-cf')).toBe(false);
    expect(spotIsCoinbaseTrade('kalshi-cf+coinbase-ws+coinbase')).toBe(false);
    expect(spotIsCoinbaseTrade('coingecko')).toBe(false);
    expect(spotIsCoinbaseTrade('unavailable')).toBe(false);
    expect(spotIsCoinbaseTrade(undefined)).toBe(false);
    expect(spotIsCoinbaseTrade(null)).toBe(false);
  });

  // FAILED before: with no snapshot yet the Strategy tab read
  // "spot: cryptocompare", a source that answers 401 and is no longer asked.
  it('names no source before one is known', () => {
    expect(page.toLowerCase()).not.toContain('cryptocompare');
    expect(page).toContain("spotSource={snap?.spotSource ?? '—'}");
  });

  // FAILED before: "the 1-min underlying (Hyperliquid)" did not say these are
  // perpetual-futures candles, nor that downloaded history uses another source.
  it('says which price the trend values are worked out from', () => {
    expect(page).toContain("from Hyperliquid's one-minute perpetual-futures price");
    expect(page).toContain("from Coinbase's spot price instead");
  });
});

describe('the Privacy page on AI analysis', () => {
  // FAILED before: only the Anthropic row said "your position"; the prompt is
  // built once for every provider.
  it('says the position goes to whichever provider was picked', () => {
    expect(privacy).toContain('whichever AI provider you picked');
    expect(privacy).toContain('your position in it (contracts, average cost,');
    expect(privacy).toContain('Your Kalshi API key is never part');
  });
});
