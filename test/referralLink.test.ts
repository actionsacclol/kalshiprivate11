import { createCipheriv, randomBytes } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { KALSHI_REFERRAL_URL } from '../src/utils/links';

/**
 * The sign-up link has to reach the browser byte-for-byte as it was issued.
 * Its utm_* params once made the shape check reject it, which would have left
 * the shipped pool empty and every install on the fallback — this runs the
 * real path: encrypted pool -> decrypt -> validate -> lock-in file -> read back.
 */
const LINK =
  'https://kalshi.com/sign-up?referral=wallst&utm_source=predictions_web_int&utm_medium=referral&utm_content=wallst';
const OLD_LINK = 'https://kalshi.com/t/c62uf1c4';
const POOL_KEY_HEX = 'c1b7e69a4d20f3585b8e17d2a94c6e0f7d31a8c25e94b06fd8427c1a90e5b3f6';

let userData = '';
vi.mock('electron', () => ({
  app: { getPath: () => userData },
  safeStorage: {
    isEncryptionAvailable: () => false,
    encryptString: () => { throw new Error('unavailable'); },
    decryptString: () => { throw new Error('unavailable'); },
  },
}));

async function freshReferrals() {
  vi.resetModules();
  return import('../electron/system/referrals');
}

function aesEncrypt(plain: string): string {
  const iv = randomBytes(12);
  const c = createCipheriv('aes-256-gcm', Buffer.from(POOL_KEY_HEX, 'hex'), iv);
  const ct = Buffer.concat([c.update(plain, 'utf-8'), c.final()]);
  return Buffer.concat([iv, c.getAuthTag(), ct]).toString('base64');
}

describe('Kalshi referral link', () => {
  beforeEach(() => { userData = mkdtempSync(join(tmpdir(), 'krypt-ref-')); });
  afterEach(() => { rmSync(userData, { recursive: true, force: true }); });

  it('a fresh install opens the link exactly as issued', async () => {
    const { getReferralUrl } = await freshReferrals();
    expect(getReferralUrl()).toBe(LINK);
  });

  it('survives the lock-in file round trip', async () => {
    (await freshReferrals()).getReferralUrl();
    const { getReferralUrl } = await freshReferrals();
    expect(getReferralUrl()).toBe(LINK);
  });

  it('an install locked to the old link moves to the new one', async () => {
    writeFileSync(join(userData, 'referral.dat'),
      JSON.stringify({ enc: 'aes', data: aesEncrypt(OLD_LINK), aes: aesEncrypt(OLD_LINK) }));
    const { getReferralUrl } = await freshReferrals();
    expect(getReferralUrl()).toBe(LINK);
  });

  it('the renderer fallback is the same link', () => {
    expect(KALSHI_REFERRAL_URL).toBe(LINK);
  });
});
