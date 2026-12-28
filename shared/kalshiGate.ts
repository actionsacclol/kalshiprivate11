// Which links to Kalshi's website the app may open, and when.
//
// The app is free; what its authors get back is the referral credit when a
// new Kalshi account is made through the app's sign-up link. That link was a
// small line under the wizard's main
// button, and the main button ("Open Kalshi's API key page"), the market's
// "Open on Kalshi" button and three other links all went to kalshi.com
// without it. Somebody with no account who pressed any of them landed on
// Kalshi's own login page and signed up there.
//
// So every link the app opens passes `gateStep`. A page on Kalshi's site opens
// directly only when this install is known to have a Kalshi account (a saved
// key, a Live account, or the user said so). Otherwise the app asks first, and
// "no" opens the sign-up link.
//
// Pure, so the rule can be unit-tested, and shared: the window reads the code
// out of the link with the same function.

function parse(url: unknown): URL | null {
  if (typeof url !== 'string') return null;
  try {
    const u = new URL(url);
    return u.protocol === 'https:' || u.protocol === 'http:' ? u : null;
  } catch {
    return null;
  }
}

/** A page of Kalshi's website: one where a visitor can make an account.
 *  docs.kalshi.com (the API reference) is not one. */
export function kalshiSite(url: unknown): boolean {
  const u = parse(url);
  if (!u) return false;
  const host = u.hostname.toLowerCase().replace(/\.$/, '');
  if (host === 'docs.kalshi.com') return false;
  return host === 'kalshi.com' || host.endsWith('.kalshi.com');
}

export type GateStep =
  /** Not Kalshi's site, or an account is known: open it as asked. */
  | 'open'
  /** This install's own sign-up link. */
  | 'signup'
  /** Kalshi's site and no account known: ask before anything opens. */
  | 'ask';

/** `referralUrl` is this install's link. Only that exact link is the sign-up
 *  link: another person's `?referral=` (an AI's web answer can carry one) is
 *  just a page on Kalshi's site, and is asked about like any other. */
export function gateStep(url: unknown, referralUrl: string, accountKnown: boolean): GateStep {
  if (!kalshiSite(url)) return 'open';
  if (url === referralUrl) return 'signup';
  return accountKnown ? 'open' : 'ask';
}

/** The code inside a sign-up link, for the person who already made an account
 *  without it: Kalshi takes a code for 72 hours after sign-up (its referral
 *  FAQ, read 2026-12-25). A short /r/ or /t/ link does not show its code. */
export function referralCode(referralUrl: unknown): string | null {
  const u = parse(referralUrl);
  if (!u || !kalshiSite(referralUrl)) return null;
  const code = u.searchParams.get('referral');
  return code && /^[\w-]{2,40}$/.test(code) ? code : null;
}
