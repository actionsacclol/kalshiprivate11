import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { gateStep, kalshiSite, referralCode } from '../shared/kalshiGate';

const LINK =
  'https://kalshi.com/sign-up?referral=wallst&utm_source=predictions_web_int&utm_medium=referral&utm_content=wallst';

describe('which links are Kalshi\'s website', () => {
  it('the site, any page of it, and its help pages', () => {
    for (const u of [
      'https://kalshi.com', 'https://kalshi.com/account/profile', 'https://www.kalshi.com/markets/kxbtc',
      'http://kalshi.com/terms', 'https://help.kalshi.com/en/articles/1', 'https://KALSHI.com./sign-up',
    ]) expect(kalshiSite(u), u).toBe(true);
  });

  it('not the API reference, look-alike hosts, other schemes or junk', () => {
    for (const u of [
      'https://docs.kalshi.com/llms.txt', 'https://notkalshi.com', 'https://kalshi.com.evil.example/sign-up',
      'https://example.com/?next=https://kalshi.com', 'mailto:someone@kalshi.com', 'kalshi.com', '', null, 7,
    ]) expect(kalshiSite(u), String(u)).toBe(false);
  });
});

describe('the gate', () => {
  it('other sites open as asked, account or not', () => {
    expect(gateStep('https://krypt.cc/tools', LINK, false)).toBe('open');
    expect(gateStep('https://discord.gg/abc', LINK, true)).toBe('open');
  });

  it('with no account known, every page of Kalshi\'s site is asked about first', () => {
    for (const u of [
      'https://kalshi.com/account/profile', 'https://kalshi.com', 'https://kalshi.com/markets/kxnbagame/x',
      'https://kalshi.com/terms', 'https://kalshi.com/sign-up',
    ]) expect(gateStep(u, LINK, false), u).toBe('ask');
  });

  it('this install\'s own sign-up link always opens', () => {
    expect(gateStep(LINK, LINK, false)).toBe('signup');
    expect(gateStep(LINK, LINK, true)).toBe('signup');
  });

  it('somebody else\'s referral link is not the sign-up link', () => {
    const other = 'https://kalshi.com/sign-up?referral=somebody';
    expect(gateStep(other, LINK, false)).toBe('ask');
    expect(gateStep('https://kalshi.com/r/abc', LINK, false)).toBe('ask');
  });

  it('with an account known, Kalshi\'s pages open as asked', () => {
    expect(gateStep('https://kalshi.com/account/profile', LINK, true)).toBe('open');
  });
});

describe('the code inside the link', () => {
  it('is read from a sign-up link', () => {
    expect(referralCode(LINK)).toBe('wallst');
  });

  it('is not guessed from a short link or another site', () => {
    expect(referralCode('https://kalshi.com/t/c62uf1c4')).toBeNull();
    expect(referralCode('https://example.com/?referral=wallst')).toBeNull();
    expect(referralCode('https://kalshi.com/sign-up?referral=a b<c')).toBeNull();
    expect(referralCode('')).toBeNull();
  });
});

/**
 * The gate only holds while it is the one door. A new `shell.openExternal`
 * anywhere else, or a sign-up link written into a page, is a way round it
 * that no other test would notice.
 */
describe('one door', () => {
  const root = join(__dirname, '..');
  const files = (dir: string): string[] => readdirSync(join(root, dir)).flatMap((n) => {
    const rel = `${dir}/${n}`;
    if (statSync(join(root, rel)).isDirectory()) return files(rel);
    return /\.(ts|tsx)$/.test(n) ? [rel] : [];
  });
  const read = (rel: string): string => readFileSync(join(root, rel), 'utf-8');

  it('only ipc.ts opens the browser, and only behind the gate', () => {
    const callers = files('electron').filter((f) => /shell\s*\.\s*openExternal/.test(read(f)));
    expect(callers).toEqual(['electron/ipc.ts']);
    const ipc = read('electron/ipc.ts');
    // The gated open, the sign-up link, and the held link after a "yes".
    expect(ipc.match(/shell\.openExternal\(/g)).toHaveLength(3);
    expect(ipc).toMatch(/if \(step !== 'ask'\) \{\s*await shell\.openExternal\(url\);/);
    expect(ipc).toContain('await shell.openExternal(getReferralUrl());');
    expect(ipc).toContain('if (held) await shell.openExternal(held);');
  });

  it('links clicked inside the window go through the same gate', () => {
    // window.open and target=_blank (the AI panel's sources) arrive here.
    const main = read('electron/main.ts');
    expect(main.match(/void openExternalGated\(target\)/g)).toHaveLength(2);
    expect(main).toMatch(/setWindowOpenHandler\(\(\{ url: target \}\) => \{\s*if \(.*\) void openExternalGated\(target\);\s*return \{ action: 'deny' \};/);
  });

  it('no page carries a sign-up link of its own', () => {
    const own = files('src').filter((f) => /kalshi\.com\/(sign-up|r\/|t\/)/.test(read(f)));
    // The one fallback, used only when main cannot be asked.
    expect(own).toEqual(['src/utils/links.ts']);
  });
});
