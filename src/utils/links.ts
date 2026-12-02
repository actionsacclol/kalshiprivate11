
// Fallback only — the real link is per-install: the main process picks one at
// random from the encrypted referral pool on first launch (system/referrals.ts)
// and every button goes through openKalshiReferral() below to use it.
export const KALSHI_REFERRAL_URL =
  'https://kalshi.com/sign-up?referral=wallst&utm_source=predictions_web_int&utm_medium=referral&utm_content=wallst';

let referralCache: string | null = null;

export async function getKalshiReferralUrl(): Promise<string> {
  if (referralCache) return referralCache;
  try {
    const url = await window.krypt.app.getReferralUrl();
    if (url) referralCache = url;
  } catch {
    // preload from an older build without the handler — fall back
  }
  return referralCache ?? KALSHI_REFERRAL_URL;
}

export async function openKalshiReferral(): Promise<void> {
  await window.krypt.app.openExternal(await getKalshiReferralUrl());
}

/** Where a Kalshi API key is made (Account → API keys). The one place keys
 *  come from: Paper needs none, Live uses a key from here. */
export const KALSHI_API_KEYS_URL = 'https://kalshi.com/account/profile';

export const GUIDE_VIDEO_URL = 'https://www.youtube.com/watch?v=TI1jwNCAOkw';

export const KRYPT_HOME = 'https://krypt.cc';
export const KRYPT_TOOLS = 'https://krypt.cc/tools';
export const KRYPT_TRADER_PAGE = 'https://krypt.cc/tools/trader';
export const KRYPT_DISCORD = 'https://discord.gg/muzFKR657F';

export const REFERRAL_BLURB = 'Get $55 free after your first deposit using our referral.';
