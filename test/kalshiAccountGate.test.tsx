import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';

/**
 * The question main asks before a page of Kalshi's website opens for somebody
 * with no sign of a Kalshi account. The dialog answers with a word; the link
 * itself never reaches it.
 */
const LINK = 'https://kalshi.com/sign-up?referral=wallst&utm_source=x';
let ask: () => void = () => {};
const kalshiAccount = vi.fn(async () => {});
const openExternal = vi.fn(async () => {});
const writeText = vi.fn(async () => {});

beforeEach(() => {
  kalshiAccount.mockClear(); openExternal.mockClear(); writeText.mockClear();
  (window as unknown as { krypt: unknown }).krypt = {
    app: {
      onKalshiAsk: (cb: () => void) => { ask = cb; return () => {}; },
      kalshiAccount, openExternal,
      getReferralUrl: async () => LINK,
    },
  };
  Object.assign(navigator, { clipboard: { writeText } });
});

async function mount(card = false) {
  const { KalshiAccountGate, SignupCard } = await import('../src/components/KalshiSignup');
  const { ToastProvider } = await import('../src/state/ToastProvider');
  render(<ToastProvider>{card ? <SignupCard /> : <KalshiAccountGate />}</ToastProvider>);
}

it('shows nothing until main asks', async () => {
  await mount();
  expect(screen.queryByTestId('kalshi-account-gate')).toBeNull();
  act(() => ask());
  expect(screen.getByText('Do you have a Kalshi account?')).toBeTruthy();
});

it('"no" asks main for the sign-up page and waits for the account', async () => {
  await mount();
  act(() => ask());
  fireEvent.click(screen.getByTestId('gate-new'));
  expect(kalshiAccount).toHaveBeenCalledWith('new');
  // Still open: the page that was asked for comes after the account exists.
  fireEvent.click(screen.getByTestId('gate-ready'));
  expect(kalshiAccount).toHaveBeenLastCalledWith('have');
  expect(screen.queryByTestId('kalshi-account-gate')).toBeNull();
  // The dialog never opens a page itself.
  expect(openExternal).not.toHaveBeenCalled();
});

it('"yes" lets the page open and closes', async () => {
  await mount();
  act(() => ask());
  fireEvent.click(screen.getByTestId('gate-have'));
  expect(kalshiAccount).toHaveBeenCalledWith('have');
  expect(screen.queryByTestId('kalshi-account-gate')).toBeNull();
});

it('closing it opens nothing and tells main to drop the page', async () => {
  await mount();
  act(() => ask());
  fireEvent.mouseDown(screen.getByTestId('kalshi-account-gate').parentElement!.parentElement!);
  expect(kalshiAccount).toHaveBeenCalledWith('cancel');
  expect(screen.queryByTestId('kalshi-account-gate')).toBeNull();
});

it('gives the link for a phone and the code for an account made without it', async () => {
  await mount();
  act(() => ask());
  await waitFor(() => expect(screen.getByTestId('signup-code').textContent).toBe('wallst'));
  fireEvent.click(screen.getByTestId('copy-signup-link'));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith(LINK));
  fireEvent.click(screen.getByTestId('copy-signup-code'));
  await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('wallst'));
});

it('the card on the API Keys page opens the sign-up link and shows the same two ways back', async () => {
  await mount(true);
  fireEvent.click(screen.getByText(/Sign up \+ claim \$55/));
  await waitFor(() => expect(openExternal).toHaveBeenCalledWith(LINK));
  await waitFor(() => expect(screen.getByTestId('signup-code').textContent).toBe('wallst'));
});
