/**
 * Which onboarding a user has been through. Bump it when onboarding gains
 * something an EXISTING user should see: anyone whose saved `onboardingSeen`
 * is lower gets it once more on their next launch, as a replay (closable,
 * disclaimer read-only, nothing written unless they act in a step).
 *
 *  1 — before 6.4 (the field didn't exist; a missing value reads as 0)
 *  2 — 6.4: AI agents front and centre, Paper | Live, the video guide
 *
 * Before this, onboarding opened only while the disclaimer was unaccepted,
 * so the whole 6.4 setup never reached anyone upgrading from 6.0.
 */
export const ONBOARDING_REVISION = 2;

/** What should open by itself on launch, if anything. */
export function autoOnboarding(
  state: { acceptedDisclaimer: boolean; onboardingSeen?: number } | null | undefined,
): 'first' | 'update' | null {
  if (!state) return null;
  if (!state.acceptedDisclaimer) return 'first';
  return (state.onboardingSeen ?? 0) < ONBOARDING_REVISION ? 'update' : null;
}
