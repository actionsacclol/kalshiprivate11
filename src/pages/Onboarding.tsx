import { useEffect, useState } from 'react';
import { ArrowRight, ExternalLink, Gift, ShieldAlert, X } from 'lucide-react';
import type { PageId } from '../App';
import { ConnectAgent } from '../components/ConnectAgent';
import { useAiApps } from '../components/connect/useAiApps';
import { AutopilotQuickstart } from '../components/AutopilotQuickstart';
import { GuideVideoCard } from '../components/GuideVideo';
import { useToast } from '../state/ToastProvider';
import { useApp } from '../state/AppStateProvider';
import { openKalshiReferral } from '../utils/links';
import { userMessage } from '../utils/errors';
import { GlassPanel } from '../components/glass/GlassPanel';
import { GLASS_TINTS } from '../components/glass/glassPresets';
import { KryptSprite } from '../components/KryptSprite';
import { GlassButton } from '../components/glass/GlassButton';

// The risks come first: the second step's buttons switch the local agent
// server on, and that used to be possible BEFORE they were accepted. The
// second step can be skipped, because a user who wants only the Terminal or
// the bot owes this app nothing about AI. No step asks for a Kalshi key: Paper
// needs none, and Go live sends people to where it is added.
const STEPS = ['start', 'agent'] as const;

// Every write this flow can make. On a replay (Settings -> Replay onboarding)
// nothing is written on arrival or on Continue; each of these needs the same
// explicit act it needs on first run.
//  - disclaimer: `state.acceptDisclaimer`. First run only. A replay shows it
//    as already accepted and read-only: it cannot be un-accepted, and
//    re-recording it would be a write the user never asked for.
//  - "Connect" and "Copy config" (connect/useAiApps.ts): the agent server on,
//    and the app's own settings file. Agents that are LIVE stay live, so it
//    asks first.
//  - Autopilot: `aiSetKey` on "Save and check"; one `config.update` (trade
//    mode PAPER) and `autopilotRunNow` on "Start", which warns first when
//    agents are live.
export function OnboardingModal({ onDone, replay = false, updated = false, onClose }: {
  /** `acted`: an AI was set up here, so its page is where to go next. False = Skip. */
  onDone: (page: PageId, acted: boolean) => void;
  /** Opened from Settings, not first run: informational, closable. */
  replay?: boolean;
  /** A replay that opened by itself after an update (GuideHost): same rules,
   *  it just says why it is here. */
  updated?: boolean;
  /** Replay only: the close button and Escape. */
  onClose?: () => void;
}) {
  const [step, setStep] = useState(0);
  const [accepted, setAccepted] = useState(false);
  // Recorded in this run: Back must not offer to un-accept it or record it twice.
  const [recorded, setRecorded] = useState(false);
  const [autopilot, setAutopilot] = useState(false);
  const toast = useToast();
  const { state, config } = useApp();
  // Replayed after acceptance, the disclaimer is something to re-read.
  const alreadyAccepted = replay && !!state?.acceptedDisclaimer;
  const at = STEPS[step];

  // The disclaimer is recorded the moment it is accepted, not at the end: the
  // AI step after it is optional, and someone who closes the app halfway
  // through it has still accepted it. The host keeps this modal open until
  // onDone, so recording it early does not close it.
  const acceptAndContinue = async (): Promise<void> => {
    if (!alreadyAccepted && !recorded) {
      if (!accepted) {
        toast.warn('Please tick the disclaimer to continue');
        return;
      }
      try {
        await window.krypt.state.acceptDisclaimer();
      } catch (e) {
        toast.error(userMessage(e));
        return;
      }
      setRecorded(true);
    }
    setStep(1);
  };

  const finish = (acted: boolean): void => {
    if (!replay) toast.success('Welcome to Krypt Trader');
    onDone('aiAgents', acted);
  };

  // A replay can be left at any point; first run cannot (the disclaimer has
  // to be answered once).
  useEffect(() => {
    if (!replay || !onClose) return undefined;
    const onKey = (e: KeyboardEvent): void => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [replay, onClose]);

  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/55">
      <GlassPanel
        preset="modal"
        tint={GLASS_TINTS.modal}
        // display through the prop, not the `flex` class: GlassPanel sets display
        // inline, which beat the class, so the middle never scrolled and a short
        // window clipped the footer with Continue in it.
        display="flex"
        className="glass-pop relative max-h-[94vh] w-[680px] max-w-[94vw] flex-col overflow-hidden rounded-3xl"
        role="dialog"
        aria-modal="true"
        aria-label={replay ? 'Onboarding (replay)' : 'Onboarding'}
      >
        {replay && onClose && (
          <button
            type="button"
            onClick={onClose}
            aria-label="Close onboarding"
            title="Close (nothing changes)"
            className="absolute right-3 top-3 z-10 grid h-7 w-7 place-items-center rounded-lg text-krypt-muted transition-colors hover:bg-white/[0.08] hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        )}
        <div className="shrink-0 bg-krypt-border pb-px">
          {at === 'start' ? (
            <div className="bg-krypt-surface2 px-8 py-6 text-center">
              <div className="mb-2 flex justify-center"><KryptSprite size={64} title="Krypt" /></div>
              <h2 className="font-semibold text-base">Krypt Trader</h2>
              <p className="mt-1 text-xs text-krypt-muted">
                Let an AI study Kalshi markets and trade with practice money.
              </p>
              {replay && (
                <p className="mx-auto mt-2 w-fit rounded-full border border-krypt-accent/40 bg-krypt-accent/10 px-2.5 py-0.5 text-xs capitalize text-krypt-accent">
                  {updated ? 'New in this version' : 'Replay'} · nothing changes unless you act in a step
                </p>
              )}
            </div>
          ) : (
            // The second step gets the room: a slim bar instead of the hero.
            <div className="flex items-center gap-3 bg-krypt-surface2 px-8 py-3">
              <KryptSprite size={28} title="Krypt" />
              <h2 className="font-semibold text-xs">Krypt Trader</h2>
              {replay && (
                <span className="rounded-full border border-krypt-accent/40 bg-krypt-accent/10 px-2 py-0.5 text-xs capitalize text-krypt-accent">
                  {updated ? 'New' : 'Replay'}
                </span>
              )}
            </div>
          )}
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-8 py-6">
          {at === 'agent' && (autopilot
            ? <AutopilotQuickstart onDone={() => finish(true)} onBack={() => setAutopilot(false)} />
            : <PickAgent onAutopilot={() => setAutopilot(true)} onConnected={() => finish(true)} />)}

          {at === 'start' && (
            <div className="space-y-4 text-sm">
              <GuideVideoCard />
              <div className="flex items-start gap-3 rounded-lg border border-krypt-loss/30 bg-krypt-loss/5 p-3 text-krypt-loss">
                <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0" />
                <div className="text-xs leading-relaxed">
                  <strong>Disclaimer.</strong> Krypt Trader is provided as-is, free.
                  Auto-trading involves risk; all P&amp;L is your own. We make no
                  guarantee of profitability. You are solely responsible for
                  compliance with Kalshi&apos;s terms of service and applicable
                  law in your jurisdiction. Always trade in Paper mode
                  before going live.
                </div>
              </div>
              <label className="flex items-start gap-3 rounded-lg border border-krypt-border bg-krypt-surface2 p-3">
                <input
                  type="checkbox"
                  checked={alreadyAccepted || accepted}
                  disabled={alreadyAccepted || recorded}
                  onChange={(e) => setAccepted(e.target.checked)}
                  className="mt-0.5 h-4 w-4 accent-krypt-accent"
                />
                <span className="text-xs text-white/90">
                  I&apos;ve read the disclaimer and accept the risks of auto-trading.
                  {alreadyAccepted && (
                    <span className="mt-0.5 block text-krypt-muted" data-testid="disclaimer-accepted">
                      You accepted this when you set up the app. It stays accepted; it is here to re-read.
                    </span>
                  )}
                </span>
              </label>
              {/* Not on a replay while Live: there it would be untrue. */}
              {config?.accountMode !== 'live' && (
                <p className="text-xs leading-relaxed text-krypt-muted" data-testid="onboarding-paper">
                  You start with ${(config?.paperBankrollUsd ?? 1000).toLocaleString()} of practice money. Nothing
                  here can spend real money until you add a Kalshi key and finish Go live.
                </p>
              )}
              <button
                type="button"
                onClick={() => void openKalshiReferral()}
                className="flex w-full items-center gap-3 rounded-lg border border-krypt-accent/40 bg-krypt-accent/10 p-3 text-left transition-colors hover:border-krypt-accent"
              >
                <Gift className="h-5 w-5 shrink-0 text-krypt-accent" />
                <div className="flex-1 text-xs">
                  <div className="text-white">No Kalshi account yet?</div>
                  <div className="text-krypt-muted">
                    Sign up with our referral — Kalshi gives you{' '}
                    <span className="text-white">$55 free</span> after your first deposit.
                  </div>
                </div>
                <ExternalLink className="h-4 w-4 text-krypt-muted" />
              </button>
            </div>
          )}
        </div>

        <div className="flex shrink-0 items-center justify-between border-t border-krypt-border bg-krypt-surface2/50 px-8 py-4">
          <div className="flex gap-1" aria-label={`Onboarding step ${step + 1} of ${STEPS.length}`}>
            {STEPS.map((id, i) => (
              <span
                key={id}
                className={
                  i === step
                    ? 'h-1.5 w-6 rounded-full bg-krypt-accent'
                    : 'h-1.5 w-1.5 rounded-full bg-krypt-border'
                }
              />
            ))}
          </div>
          {at === 'start' ? (
            <GlassButton
              variant="primary"
              data-testid="onboarding-continue"
              onClick={() => void acceptAndContinue()}
            >
              Continue <ArrowRight className="h-4 w-4" />
            </GlassButton>
          ) : (
            <div className="flex items-center gap-2">
              {/* The Autopilot setup has its own Back: two on one screen is one too many. */}
              {!autopilot && (
                <button type="button" onClick={() => setStep(0)} className="krypt-btn-ghost">
                  Back
                </button>
              )}
              <button type="button" onClick={() => finish(false)} className="krypt-btn-ghost">
                Skip
              </button>
            </div>
          )}
        </div>
      </GlassPanel>
    </div>
  );
}

/** Its own component, so the app looks for AI apps only once this step opens. */
function PickAgent({ onAutopilot, onConnected }: { onAutopilot: () => void; onConnected: () => void }) {
  const api = useAiApps();
  return <ConnectAgent api={api} onAutopilot={onAutopilot} onConnected={onConnected} />;
}
