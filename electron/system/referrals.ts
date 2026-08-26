import { app, safeStorage } from 'electron';
import { createDecipheriv, createCipheriv, randomBytes, randomInt } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { REFERRAL_POOL_ENC } from './referral-pool.gen';

// Referral rotation: the app ships an encrypted pool of user-donated Kalshi
// referral links (see scripts/referrals.mjs). On first launch this install
// picks ONE at random, persists only that link (OS-encrypted where available),
// and never reads the pool again — the losing links exist only in memory for
// the duration of the pick. The choice survives updates and factory reset:
// referral.dat sits in userData root, which version maintenance preserves and
// factoryReset (a DB-row wipe) never touches.

// Must match POOL_KEY_HEX in scripts/referrals.mjs. Tamper-deterrence, not
// secrecy — the app has to decrypt at runtime.
const POOL_KEY_HEX =
  'c1b7e69a4d20f3585b8e17d2a94c6e0f7d31a8c25e94b06fd8427c1a90e5b3f6';

const FALLBACK_URL =
  'https://kalshi.com/sign-up/?referral=b1483a75-2984-48c0-87d4-42a1d4714e78';

// Accepts both link shapes users send: full sign-up links and /r/ short links.
const VALID_RE = /^https:\/\/kalshi\.com\/(r\/[\w-]+|sign-up\/?\?referral=[\w-]+)$/i;

const chosenFile = (): string => join(app.getPath('userData'), 'referral.dat');

let memo: string | null = null;

function aesDecrypt(blobB64: string): string {
  const raw = Buffer.from(blobB64, 'base64');
  const d = createDecipheriv(
    'aes-256-gcm', Buffer.from(POOL_KEY_HEX, 'hex'), raw.subarray(0, 12),
  );
  d.setAuthTag(raw.subarray(12, 28));
  return Buffer.concat([d.update(raw.subarray(28)), d.final()]).toString('utf-8');
}

function aesEncrypt(plain: string): string {
  const iv = randomBytes(12);
  const c = createCipheriv('aes-256-gcm', Buffer.from(POOL_KEY_HEX, 'hex'), iv);
  const ct = Buffer.concat([c.update(plain, 'utf-8'), c.final()]);
  return Buffer.concat([iv, c.getAuthTag(), ct]).toString('base64');
}

function readChosen(): string | null {
  const f = chosenFile();
  if (!existsSync(f)) return null;
  let rec: { enc?: string; data?: string; aes?: string };
  try {
    rec = JSON.parse(readFileSync(f, 'utf-8'));
  } catch {
    return null; // corrupt/foreign file -> re-pick below
  }
  // Try the OS-bound record first, then the AES copy. The AES fallback matters
  // on Linux/macOS: the safeStorage backend can change between sessions
  // (keyring vs basic_text, signed vs dev build), which would otherwise look
  // like corruption and silently re-roll the locked referrer.
  for (const attempt of [
    () => (rec.enc === 'os' && rec.data
      ? safeStorage.decryptString(Buffer.from(rec.data as string, 'base64')) : null),
    () => (rec.enc === 'aes' && rec.data ? aesDecrypt(rec.data as string) : null),
    () => (rec.aes ? aesDecrypt(rec.aes as string) : null),
  ]) {
    try {
      const url = attempt();
      if (url && VALID_RE.test(url)) return url;
    } catch {   }
  }
  return null;
}

function writeChosen(url: string): void {
  const f = chosenFile();
  try { mkdirSync(app.getPath('userData'), { recursive: true }); } catch {   }
  const os = safeStorage.isEncryptionAvailable();
  // Always keep an AES copy alongside the OS-encrypted one as a decrypt
  // fallback (loses nothing — the AES key already ships in the app).
  const rec = {
    enc: os ? 'os' : 'aes',
    data: os
      ? safeStorage.encryptString(url).toString('base64')
      : aesEncrypt(url),
    aes: aesEncrypt(url),
  };
  // Atomic tmp+rename so a mid-write kill can't leave a corrupt file that
  // re-rolls the referrer on the next launch.
  const tmp = `${f}.tmp`;
  writeFileSync(tmp, JSON.stringify(rec), 'utf-8');
  renameSync(tmp, f);
}

function pickFromPool(): string {
  const pool = (JSON.parse(aesDecrypt(REFERRAL_POOL_ENC)) as string[])
    .filter((u) => VALID_RE.test(u));
  if (pool.length === 0) return FALLBACK_URL;
  return pool[pool.length === 1 ? 0 : randomInt(pool.length)];
}

/** The referral link this install is locked to — picked at random from the
 *  encrypted pool on first launch, then read back on every later one. Call
 *  after app ready (safeStorage). Never throws; falls back to the default
 *  link if the pool or the persisted choice is unreadable. */
export function getReferralUrl(): string {
  if (memo) return memo;
  try {
    const existing = readChosen();
    if (existing) {
      memo = existing;
      return memo;
    }
    const picked = pickFromPool();
    // Memoize BEFORE persisting: if the write fails (AV lock, disk full) the
    // picked donor link still serves this session instead of silently falling
    // back to the owner's link; persistence just retries next launch.
    memo = picked;
    try {
      writeChosen(picked);
    } catch {   }
    return memo;
  } catch {
    return FALLBACK_URL;
  }
}
