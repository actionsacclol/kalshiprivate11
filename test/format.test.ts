import { afterEach, describe, expect, it, vi } from 'vitest';
import { fmtDateTime, fmtRelative, fmtTimeShort, parseTime } from '../src/utils/format';

/** The backend writes UTC, sometimes without saying so. Read as local time,
 *  "Next run at" was hours off for everyone not on UTC. */
const home = process.env.TZ;
afterEach(() => {
  if (home === undefined) delete process.env.TZ; else process.env.TZ = home;
  vi.useRealTimers();
});

describe.each([['America/New_York', 300], ['Asia/Tokyo', -540]])('times in %s', (tz, offset) => {
  const AT = Date.UTC(2026, 11, 24, 18, 30, 15);
  const same = ['2026-12-24 18:30:15', '2026-12-24T18:30:15', '2026-12-24T18:30:15.000000',
    '2026-12-24T18:30:15Z', '2026-12-24T18:30:15+00:00', '2026-12-24T13:30:15-05:00'];

  it('reads a time without a zone as UTC, and keeps a zone that is there', () => {
    process.env.TZ = tz;
    expect(new Date(AT).getTimezoneOffset()).toBe(offset); // the zone really changed
    for (const iso of same) expect(parseTime(iso).getTime(), iso).toBe(AT);
    expect(parseTime('2026-12-24 18:30').getTime()).toBe(AT - 15_000);
    expect(parseTime('2026-12-24').getTime()).toBe(Date.UTC(2026, 11, 24));
  });

  it('shows the same moment whichever way it was written', () => {
    process.env.TZ = tz;
    vi.useFakeTimers({ now: AT + 5 * 60_000 });
    for (const iso of same) {
      expect(fmtRelative(iso), iso).toBe('5m ago');
      expect(fmtTimeShort(iso), iso).toBe(fmtTimeShort(same[3]));
      expect(fmtDateTime(iso), iso).toBe(fmtDateTime(same[3]));
    }
  });
});

it('hands back what is not a time', () => {
  expect(fmtDateTime('soon')).toBe('soon');
  expect(fmtRelative('soon')).toBe('soon');
  expect(fmtDateTime(null)).toBe('—');
});

describe('a share is not a change', () => {
  it('has no sign: a win rate once read "+62.5%"', async () => {
    const { fmtShare, fmtPct } = await import('../src/utils/format');
    expect(fmtShare(62.5)).toBe('62.5%');
    expect(fmtShare(0)).toBe('0.0%');
    expect(fmtShare(10, 0)).toBe('10%');
    expect(fmtShare(null)).toBe('—');
    expect(fmtPct(62.5)).toBe('+62.5%');
  });
});
