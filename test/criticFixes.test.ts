import { describe, expect, it } from 'vitest';
import { codeIn } from '../src/components/scripts/AiPack';
import { fmtSigned, fmtUsd } from '../src/utils/format';
import { hitRateCounted } from '../src/utils/stats';
import { plainSkip } from '../src/utils/words';
import { computeTradeWarnings } from '../src/utils/warnings';
import { openSettingsOn, takeSettingsTab } from '../src/utils/settingsTab';
import type { TraderConfig } from '@shared/types';

/** Faults three first-time users hit in the 7.0 build. */

describe('a signed number', () => {
  it('never reads "+-3.0"', () => {
    expect(fmtSigned(-3)).toBe('-3.0');
    expect(fmtSigned(7.52)).toBe('+7.5');
    expect(fmtSigned(0)).toBe('0.0');
    expect(fmtSigned(0.04)).toBe('0.0');
    expect(fmtSigned(-0.04)).toBe('-0.0');
  });
});

describe('a dollar amount', () => {
  it('is rounded to the cent before it is formatted', () => {
    expect(fmtUsd(999.996)).toBe(fmtUsd(1000));
    expect(fmtUsd(-0.004)).toBe('$0.00');
    expect(fmtUsd(-0.004, { sign: true })).toBe('$0.00');
    expect(fmtUsd(-0.67, { sign: true })).toBe('-$0.67');
    expect(fmtUsd(0.05, { sign: true })).toBe('+$0.05');
  });
});

describe('the code in an AI reply', () => {
  const script = 'def decide(ctx):\n    return None';
  it('is its code block, whatever the chat wrote around it', () => {
    expect(codeIn(`Sure! Here it is:\n\`\`\`python\n${script}\n\`\`\`\nGood luck.`)).toBe(`${script}\n`);
    expect(codeIn(`\`\`\`\n${script}\n\`\`\``)).toBe(`${script}\n`);
  });
  it('is the block that holds a script when there are several', () => {
    expect(codeIn(`Run \`\`\`bash\npip install x\n\`\`\` then\n\`\`\`python\n${script}\n\`\`\``)).toBe(`${script}\n`);
  });
  it('is the whole reply when the reply is only code', () => {
    expect(codeIn(`# name: Mine\n${script}`)).toBe(`# name: Mine\n${script}\n`);
  });
  it('is nothing when the chat answered in words: that was saved as a strategy', () => {
    expect(codeIn('I would buy the favorite late in the window, when it costs 80 to 95 cents.')).toBeNull();
    expect(codeIn('```\njust some text\n```')).toBeNull();
    expect(codeIn('')).toBeNull();
  });
});

describe('why the main bot passed on a trade', () => {
  it('is said in words', () => {
    expect(plainSkip('net edge -3.1 < 5')).toBe('edge after fees was -3.1, your minimum is 5');
    expect(plainSkip('conf 41.0 < 55')).toBe('confidence was 41.0, your minimum is 55');
    expect(plainSkip('entry 97c > 85c')).toBe('price 97¢ is over your maximum of 85¢');
    expect(plainSkip('whales disabled')).toBe('big-trade signals are switched off');
  });
  it('shows a reason it does not know as it came', () => {
    expect(plainSkip('something new')).toBe('something new');
  });
});

describe('time left on a download', () => {
  it('waits for 20 seconds of progress, then goes by the pace seen', async () => {
    const { minutesLeft } = await import('../src/components/HistoryCard');
    const first = { done: 0, at: 0 };
    expect(minutesLeft(first, { done: 30, total: 19929 }, 5_000)).toBeNull();
    expect(minutesLeft(first, { done: 0, total: 19929 }, 60_000)).toBeNull();
    // 329 markets in 65 s leaves 19,600: about 65 minutes.
    expect(minutesLeft(first, { done: 329, total: 19929 }, 65_000)).toBe(65);
    expect(minutesLeft(null, { done: 329, total: 19929 }, 65_000)).toBeNull();
  });
});

describe('a win rate over a handful of signals', () => {
  it('shows how few it is counted over', () => {
    expect(hitRateCounted({ resolved: 2, winRate: 100 })).toBe('100.0% (2)');
    expect(hitRateCounted({ resolved: 40, winRate: 55 })).toBe('55.0%');
    expect(hitRateCounted({ resolved: 0, winRate: 0 })).toBe('—');
    expect(hitRateCounted(null)).toBe('—');
  });
});

describe('a main bot that follows no signals', () => {
  const cfg = (over: Partial<TraderConfig>): TraderConfig => ({
    enableTrading: false, tradeWhales: false, tradeMomentum: false, tradeConvergence: false,
    allowedCategories: null, allowedWhaleCategories: null, allowedMomentumCategories: null,
    allowedMomentumSignalTypes: ['trade_cluster'], ...over,
  } as TraderConfig);
  const ids = (c: TraderConfig): string[] => computeTradeWarnings(c, null).map((w) => w.id);

  it('is not a red warning on a new install, where the bot is off', () => {
    expect(ids(cfg({}))).not.toContain('no-sources');
  });

  it('is one once the bot is switched on, and says where the switch is', () => {
    const w = computeTradeWarnings(cfg({ enableTrading: true }), null).find((x) => x.id === 'no-sources');
    expect(w?.severity).toBe('block');
    expect(w?.message).toContain('Settings, under Bot signals');
    expect(ids(cfg({ enableTrading: true, tradeWhales: true }))).not.toContain('no-sources');
  });

  it('opens Settings on the tab that holds the switch, once', () => {
    // Seen 2026-12-26: "Open Settings" landed on General.
    const w = computeTradeWarnings(cfg({ enableTrading: true }), null).find((x) => x.id === 'no-sources');
    expect(w?.tab).toBe('signals');
    expect(takeSettingsTab()).toBe('general');
    openSettingsOn('signals');
    expect(takeSettingsTab()).toBe('signals');
    expect(takeSettingsTab()).toBe('general');
  });
});
