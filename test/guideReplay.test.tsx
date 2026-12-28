import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { TraderConfig } from '@shared/types';
import { GuideHost } from '../src/components/tour/GuideHost';
import { TOUR_OFFERED_KEY } from '../src/components/tour/useTour';
import type { AiAppState } from '@shared/aiApps';
import type { PageId } from '../src/state/lastPage';

/**
 * Replay onboarding (Settings) and the first-run tour offer.
 *
 * A replay is UI state: opening it must not re-record the disclaimer or
 * write any setting, and stepping through it must write only what the user
 * explicitly does in a step, exactly as on first run.
 */

const app = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn(), push: vi.fn() }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => app.value }));
vi.mock('../src/state/ToastProvider', () => ({ useToast: () => toast }));
// The setup writes only on its own buttons (test/autopilotSetup.test.tsx); here
// it stands in for "Start was pressed" and its Back.
vi.mock('../src/components/AutopilotQuickstart', () => ({
  AutopilotQuickstart: ({ onDone, onBack }: { onDone: () => void; onBack: () => void }) => (
    <>
      <button type="button" onClick={onDone}>quickstart-done</button>
      <button type="button" onClick={onBack}>quickstart-back</button>
    </>
  ),
}));

let krypt: {
  state: { acceptDisclaimer: ReturnType<typeof vi.fn> };
  config: { update: ReturnType<typeof vi.fn> };
  terminal: Record<string, ReturnType<typeof vi.fn>>;
};

function setApp(cfg: Partial<TraderConfig>, accepted: boolean): void {
  app.value = {
    state: { acceptedDisclaimer: accepted },
    config: { accountMode: 'paper', paperBankrollUsd: 1000, ...cfg },
    backend: { status: 'running', authOk: false },
    refresh: { state: vi.fn(async () => {}) },
  };
}

beforeEach(() => {
  localStorage.clear();
  toast.success.mockClear();
  toast.warn.mockClear();
  krypt = {
    state: { acceptDisclaimer: vi.fn(async () => ({ ok: true })) },
    config: { update: vi.fn(async () => ({ ok: true })) },
    terminal: {
      onMcpToolCall: vi.fn(() => () => {}),
      mcpSeen: vi.fn(async () => ({ clients: [] })),
      mcpCopyConfig: vi.fn(async () => ({ ok: true })),
      mcpConnectApp: vi.fn(async () => ({ ok: true, message: '' })),
      mcpApps: vi.fn(async (): Promise<AiAppState[]> => [{ id: 'claude-code', found: true, entry: 'none', addedAt: null, seenAt: null }]),
    },
  };
  (window as unknown as { krypt: unknown }).krypt = krypt;
});

const cont = async (): Promise<void> => {
  fireEvent.click(screen.getByTestId('onboarding-continue'));
  await flush();
};
/** Press Connect beside the one app found, and wait for all of it. */
const connect = async (): Promise<void> => {
  await flush();
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
  await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });
};
const flush = async (): Promise<void> => { await act(async () => { await Promise.resolve(); }); };

async function openReplay(setPage = vi.fn()) {
  const { GettingStartedCard } = await import('../src/pages/Settings');
  const utils = render(
    <GuideHost needsOnboarding={false} page="settings" setPage={setPage}>
      <GettingStartedCard />
    </GuideHost>,
  );
  fireEvent.click(screen.getByTestId('settings-replay-onboarding'));
  return { ...utils, setPage };
}

describe('Replay onboarding', () => {
  it('opens at step 1 and writes nothing: not the disclaimer, not a setting, not the page', async () => {
    setApp({ mcpEnabled: true, mcpTradeMode: 'paper' }, true);
    const { setPage } = await openReplay();
    expect(screen.getByRole('dialog', { name: 'Onboarding (replay)' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Krypt Trader' })).toBeTruthy();
    expect(screen.getByLabelText('Onboarding step 1 of 2')).toBeTruthy();
    // Informational: shown as accepted, cannot be un-ticked.
    expect(screen.getByTestId('disclaimer-accepted')).toBeTruthy();
    const box = screen.getByRole('checkbox') as HTMLInputElement;
    expect(box.checked).toBe(true);
    expect(box.disabled).toBe(true);
    await cont(); // -> the AI step, without re-recording anything
    expect(screen.getByLabelText('Onboarding step 2 of 2')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Skip' }));
    await flush();

    expect(screen.queryByRole('dialog', { name: 'Onboarding (replay)' })).toBeNull();
    expect(krypt.state.acceptDisclaimer).not.toHaveBeenCalled();
    expect(krypt.config.update).not.toHaveBeenCalled();
    expect(setPage).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
    // The first-run tour offer belongs to first run only.
    expect(screen.queryByTestId('tour-offer')).toBeNull();
  });

  it('says what practice money there is, but not to someone who is Live', async () => {
    setApp({ paperBankrollUsd: 2500 }, true);
    const { unmount } = await openReplay();
    expect(screen.getByTestId('onboarding-paper').textContent).toMatch(/^You start with \$2.?500 of practice money\. Nothing here can spend real money until you add a Kalshi key and finish Go live\.$/);
    expect(screen.getByText('$55 free')).toBeTruthy();
    unmount();
    setApp({ accountMode: 'live' }, true);
    await openReplay();
    expect(screen.queryByTestId('onboarding-paper')).toBeNull();
  });

  it('closes from the close button or Escape, untouched', async () => {
    setApp({ mcpEnabled: true, mcpTradeMode: 'paper' }, true);
    await openReplay();
    fireEvent.click(screen.getByLabelText('Close onboarding'));
    expect(screen.queryByRole('dialog', { name: 'Onboarding (replay)' })).toBeNull();
    fireEvent.click(screen.getByTestId('settings-replay-onboarding'));
    expect(screen.getByRole('dialog', { name: 'Onboarding (replay)' })).toBeTruthy();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog', { name: 'Onboarding (replay)' })).toBeNull();
    expect(krypt.config.update).not.toHaveBeenCalled();
    expect(krypt.state.acceptDisclaimer).not.toHaveBeenCalled();
  });

  it('with agents LIVE, says so, asks, and connecting does not switch them to paper', async () => {
    setApp({ mcpEnabled: true, mcpTradeMode: 'live' }, true);
    const { setPage } = await openReplay();
    await cont(); // -> the AI step
    await flush();
    expect(screen.getByTestId('connect-live-note').textContent).toBe('Agent trading is LIVE. An AI you connect here can spend real money.');
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    await connect();
    expect(confirm.mock.calls[0][0]).toContain('REAL-money');
    expect(krypt.terminal.mcpConnectApp).toHaveBeenCalledWith({ client: 'claude-code', agentId: 'default' });
    expect(krypt.config.update).not.toHaveBeenCalled();
    // Something was set up, so its page is next, on a replay too.
    expect(screen.queryByRole('dialog', { name: 'Onboarding (replay)' })).toBeNull();
    expect(setPage).toHaveBeenCalledWith('aiAgents');
  });

  it('with agents LIVE and the server off, asks before switching it on, and never writes paper', async () => {
    setApp({ mcpEnabled: false, mcpTradeMode: 'live' }, true);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    await openReplay();
    await cont();
    await connect();
    expect(confirm).toHaveBeenCalledTimes(1);
    // Declined: nothing written, no app touched.
    expect(krypt.config.update).not.toHaveBeenCalled();
    expect(krypt.terminal.mcpConnectApp).not.toHaveBeenCalled();

    confirm.mockReturnValue(true);
    await connect();
    expect(krypt.config.update).toHaveBeenCalledTimes(1);
    expect(krypt.config.update).toHaveBeenCalledWith({ mcpEnabled: true });
    expect(krypt.terminal.mcpConnectApp).toHaveBeenCalledTimes(1);
  });

  it('first run: nothing can be switched on before the risks are accepted', async () => {
    setApp({ mcpEnabled: false, mcpTradeMode: 'paper' }, false);
    render(<GuideHost needsOnboarding page="dashboard" setPage={vi.fn()}><div /></GuideHost>);
    expect(screen.queryByTestId('connect-autopilot-setup')).toBeNull();
    expect(krypt.terminal.mcpApps).not.toHaveBeenCalled();
    // Continue without ticking: refused, still on the disclaimer.
    await cont();
    expect(toast.warn).toHaveBeenCalledWith('Please tick the disclaimer to continue');
    expect(krypt.state.acceptDisclaimer).not.toHaveBeenCalled();
    expect(screen.getByRole('checkbox')).toBeTruthy();
    expect(screen.queryByText('Copy config')).toBeNull();
  });

  it('first run: Connect switches the server on, never to live, and lands on AI Agents', async () => {
    setApp({ mcpEnabled: false, mcpTradeMode: 'paper' }, false);
    const setPage = vi.fn();
    render(<GuideHost needsOnboarding page="dashboard" setPage={setPage}><div /></GuideHost>);
    fireEvent.click(screen.getByRole('checkbox'));
    await cont();
    expect(krypt.state.acceptDisclaimer).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('connect-live-note')).toBeNull();
    await connect();
    expect(krypt.config.update.mock.calls[0][0]).toMatchObject({ mcpEnabled: true });
    expect(JSON.stringify(krypt.config.update.mock.calls)).not.toContain('"live"');
    expect(setPage).toHaveBeenCalledWith('aiAgents');
    expect(screen.queryByRole('dialog', { name: 'Onboarding' })).toBeNull();
  });

  it('first run: an app that did not take the connection keeps onboarding open', async () => {
    setApp({ mcpEnabled: true, mcpTradeMode: 'paper' }, false);
    krypt.terminal.mcpConnectApp.mockResolvedValue({ ok: false, message: 'Its settings file has a mistake.' });
    render(<GuideHost needsOnboarding page="dashboard" setPage={vi.fn()}><div /></GuideHost>);
    fireEvent.click(screen.getByRole('checkbox'));
    await cont();
    await connect();
    expect(screen.getByRole('dialog', { name: 'Onboarding' })).toBeTruthy();
  });

  it('first run: going back does not un-accept the disclaimer or record it twice', async () => {
    setApp({ mcpEnabled: true, mcpTradeMode: 'paper' }, false);
    render(<GuideHost needsOnboarding page="dashboard" setPage={vi.fn()}><div /></GuideHost>);
    fireEvent.click(screen.getByRole('checkbox'));
    await cont();
    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    expect((screen.getByRole('checkbox') as HTMLInputElement).disabled).toBe(true);
    await cont();
    expect(screen.getByLabelText('Onboarding step 2 of 2')).toBeTruthy();
    expect(krypt.state.acceptDisclaimer).toHaveBeenCalledTimes(1);
  });

  it('someone with no AI app sets up Autopilot in the same step', async () => {
    krypt.terminal.mcpApps.mockResolvedValue([]);
    setApp({ mcpEnabled: true, mcpTradeMode: 'paper' }, true);
    const { setPage } = await openReplay();
    await cont();
    await flush();
    expect(screen.getByText(/No AI app that can connect was found here/)).toBeTruthy();
    expect(screen.getByText('Copy the guide')).toBeTruthy();
    fireEvent.click(screen.getByTestId('connect-autopilot-setup'));
    // One Back on the screen: the setup's own.
    expect(screen.queryByRole('button', { name: 'Back' })).toBeNull();
    fireEvent.click(screen.getByText('quickstart-back'));
    fireEvent.click(screen.getByTestId('connect-autopilot-setup'));
    fireEvent.click(screen.getByText('quickstart-done'));
    expect(setPage).toHaveBeenCalledWith('aiAgents');
    expect(screen.queryByRole('dialog', { name: 'Onboarding (replay)' })).toBeNull();
  });

  it('with the engine stopped, the AI step says why and its buttons stay disabled', async () => {
    setApp({ mcpEnabled: true, mcpTradeMode: 'paper' }, true);
    (app.value as { backend: unknown }).backend = { status: 'stopped', authOk: false };
    await openReplay();
    await cont();
    expect(screen.getByTestId('connect-engine-down').textContent).toContain('Restart');
    expect(krypt.terminal.mcpApps).not.toHaveBeenCalled();
    for (const name of ['Copy config', 'Set up Autopilot']) {
      expect((screen.getByText(name).closest('button') as HTMLButtonElement).disabled, name).toBe(true);
    }
  });
});

describe('the first-run tour offer', () => {
  const host = (page: PageId, setPage = vi.fn()) => (
    <GuideHost needsOnboarding page={page} setPage={setPage}>
      <button data-tour="nav-aiAgents">AI Agents</button>
    </GuideHost>
  );
  /** Through onboarding, which lands on AI Agents. */
  async function finishFirstRun(setPage = vi.fn()) {
    setApp({ mcpEnabled: false, mcpTradeMode: 'paper' }, false);
    const utils = render(host('dashboard', setPage));
    fireEvent.click(screen.getByRole('checkbox'));
    await cont();
    utils.rerender(host('aiAgents', setPage));
    fireEvent.click(screen.getByText('Skip'));
    await flush();
    return utils;
  }

  it('waits until the user leaves AI Agents, shows once, and never again', async () => {
    const setPage = vi.fn();
    const first = await finishFirstRun(setPage);
    expect(krypt.state.acceptDisclaimer).toHaveBeenCalledTimes(1);
    expect(setPage).toHaveBeenCalledWith('aiAgents');
    // Not over the page with the next step on it, and not used up either.
    expect(screen.queryByTestId('tour-offer')).toBeNull();
    expect(localStorage.getItem(TOUR_OFFERED_KEY)).toBeNull();

    first.rerender(host('terminal'));
    expect(screen.getByTestId('tour-offer').textContent).toContain('Take a 1-minute tour of the app?');
    expect(localStorage.getItem(TOUR_OFFERED_KEY)).toBe('1');
    fireEvent.click(screen.getByText('Not now'));
    expect(screen.queryByTestId('tour-offer')).toBeNull();
    // It does not start the tour by itself.
    expect(screen.queryByTestId('tour')).toBeNull();
    first.unmount();

    (await finishFirstRun()).rerender(host('terminal'));
    expect(screen.queryByTestId('tour-offer')).toBeNull();
  });

  it('Start opens the tour', async () => {
    (await finishFirstRun()).rerender(host('terminal'));
    fireEvent.click(screen.getByText('Start'));
    expect(screen.queryByTestId('tour-offer')).toBeNull();
    expect(screen.getByTestId('tour')).toBeTruthy();
    expect(screen.getByRole('dialog').querySelector('h2')!.textContent).toBe('AI Agents');
  });
});
