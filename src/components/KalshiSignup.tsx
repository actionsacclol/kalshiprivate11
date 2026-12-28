import { useEffect, useState } from 'react';
import { Copy, ExternalLink, Gift } from 'lucide-react';
import { referralCode } from '@shared/kalshiGate';
import { useToast } from '../state/ToastProvider';
import { getKalshiReferralUrl, openKalshiReferral } from '../utils/links';
import { DialogShell } from './common';
import { GlassButton } from './glass/GlassButton';

/** This install's sign-up link ('' until main answers). */
function useReferralLink(): string {
  const [link, setLink] = useState('');
  useEffect(() => {
    let live = true;
    void getKalshiReferralUrl().then((u) => { if (live) setLink(u); });
    return () => { live = false; };
  }, []);
  return link;
}

/**
 * The two ways a new account misses the link, each with its way back:
 * signing up on a phone (Kalshi's app from the store carries no link), and
 * having signed up already (Kalshi takes a code for 72 hours afterwards; its
 * referral FAQ, read 2026-12-25).
 */
export function SignupExtras() {
  const toast = useToast();
  const link = useReferralLink();
  const code = referralCode(link);
  const copy = (text: string, done: () => void): void => {
    void navigator.clipboard.writeText(text)
      .then(done)
      .catch(() => toast.error('Could not reach the clipboard.'));
  };
  return (
    <div className="space-y-2 text-xs text-krypt-muted" data-testid="signup-extras">
      <p>
        Signing up on your phone? Open this link there first, before you install Kalshi&apos;s app.{' '}
        <button
          type="button"
          className="text-krypt-accent hover:underline"
          disabled={!link}
          data-testid="copy-signup-link"
          onClick={() => copy(link, () => toast.success('Sign-up link copied.'))}
        >
          <Copy className="mr-1 inline h-3 w-3" />Copy the link
        </button>
      </p>
      {code && (
        <p>
          Made your account in the last 3 days without the link? Kalshi still takes a referral
          code for 72 hours after sign-up. In Kalshi&apos;s app: Explore, the menu, Your rewards,
          Have a code?{' '}
          <span className="font-mono text-white" data-testid="signup-code">{code}</span>{' '}
          <button
            type="button"
            className="text-krypt-accent hover:underline"
            data-testid="copy-signup-code"
            onClick={() => copy(code, () => toast.success('Referral code copied.'))}
          >
            <Copy className="mr-1 inline h-3 w-3" />Copy the code
          </button>
        </p>
      )}
    </div>
  );
}

/** The sign-up offer, where somebody is about to need a Kalshi account. */
export function SignupCard() {
  return (
    <div className="mb-4 rounded-lg border border-krypt-accent/40 bg-krypt-accent/10 p-4" data-testid="signup-card">
      <div className="flex flex-col items-start gap-3 md:flex-row md:items-center">
        <div className="grid h-10 w-10 shrink-0 place-items-center rounded-lg bg-krypt-accent">
          <Gift className="h-5 w-5 text-white" />
        </div>
        <div className="flex-1 text-sm">
          <div className="font-medium text-white">No Kalshi account yet?</div>
          <div className="mt-0.5 text-xs text-krypt-muted">
            Sign up through our referral and Kalshi gives you{' '}
            <span className="text-white">$55 free</span> after your first deposit.
          </div>
        </div>
        <button
          onClick={() => void openKalshiReferral()}
          className="krypt-btn-primary"
        >
          <Gift className="h-4 w-4" /> Sign up + claim $55 <ExternalLink className="h-3 w-3" />
        </button>
      </div>
      <div className="mt-3 border-t border-krypt-accent/20 pt-3">
        <SignupExtras />
      </div>
    </div>
  );
}

/**
 * "Do you have a Kalshi account?", asked by the main process when a button
 * would open Kalshi's website and this install has no sign of an account
 * (shared/kalshiGate.ts). Main holds the link that was asked for; this dialog
 * only answers with a word.
 */
export function KalshiAccountGate() {
  const [stage, setStage] = useState<'closed' | 'ask' | 'signup'>('closed');
  useEffect(() => window.krypt.app.onKalshiAsk?.(() => setStage('ask')), []);
  if (stage === 'closed') return null;

  const answer = (a: 'new' | 'have' | 'cancel'): void => {
    void window.krypt.app.kalshiAccount(a);
    setStage(a === 'new' ? 'signup' : 'closed');
  };

  return (
    <DialogShell onClose={() => answer('cancel')} maxWidth="max-w-md">
      <div data-testid="kalshi-account-gate">
        {stage === 'ask' ? (
          <>
            <div className="text-base font-semibold text-white">Do you have a Kalshi account?</div>
            <p className="mt-2 text-sm text-krypt-muted">
              This opens Kalshi&apos;s website. If you are new to Kalshi, make your account through
              our link first: Kalshi gives you <span className="text-white">$55 free</span> after
              your first deposit, and the referral credit goes to the authors. It costs you nothing.
            </p>
            <div className="mt-4 flex flex-col gap-2">
              <GlassButton variant="primary" data-testid="gate-new" onClick={() => answer('new')}>
                <Gift className="h-4 w-4" /> No, create one and claim $55 <ExternalLink className="h-3 w-3" />
              </GlassButton>
              <GlassButton variant="default" data-testid="gate-have" onClick={() => answer('have')}>
                Yes, I have one
              </GlassButton>
            </div>
          </>
        ) : (
          <>
            <div className="text-base font-semibold text-white">Kalshi&apos;s sign-up page is open in your browser</div>
            <p className="mt-2 text-sm text-krypt-muted">
              Make your account there, then come back here.
            </p>
            <div className="mt-4 flex flex-col gap-2">
              <GlassButton variant="primary" data-testid="gate-ready" onClick={() => answer('have')}>
                My account is ready
              </GlassButton>
              <GlassButton variant="default" data-testid="gate-again" onClick={() => answer('new')}>
                Open the sign-up page again <ExternalLink className="h-3 w-3" />
              </GlassButton>
            </div>
          </>
        )}
        <div className="mt-4 border-t border-krypt-border pt-3">
          <SignupExtras />
        </div>
      </div>
    </DialogShell>
  );
}
