import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AiAppsApi } from '../src/components/connect/useAiApps';
import type { NextStep } from '../src/utils/agentNext';

/** The one card: each state's words, one bright button at most, and what a button writes. */

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn(), push: vi.fn() }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => ({ config: {}, backend: { status: 'running' }, refresh: {} }) }));
vi.mock('../src/state/ToastProvider', () => ({ useToast: () => toast }));
vi.mock('../src/components/AutopilotQuickstart', () => ({ AutopilotQuickstart: () => <p>setup</p> }));
vi.mock('../src/components/glass/GlassButton', () => ({
  GlassButton: ({ variant, children, onClick, disabled }: Record<string, never>) => (
    <button type="button" data-bright={variant === 'primary' || undefined} onClick={onClick} disabled={disabled}>{children}</button>
  ),
}));
const { NextCard } = await import('../src/components/agents/NextCard');
const { PasteCard } = await import('../src/components/connect/PasteCard');
const { LATE_MS } = await import('../src/components/connect/AppRow');

const patch = vi.fn(async () => {});
const setView = vi.fn();
const onOpen = vi.fn();
const onRunNow = vi.fn(async () => {});
let api: AiAppsApi;
beforeEach(() => {
  vi.clearAllMocks();
  api = {
    apps: [
      { id: 'cursor', found: true, entry: 'none', addedAt: null, seenAt: null },
      { id: 'claude-desktop', found: true, entry: 'none', addedAt: null, seenAt: null },
    ],
    busy: null, now: 0, engineDown: false, live: false, fixing: false,
    connect: vi.fn(async (ids) => ids), copy: vi.fn(), guide: vi.fn(), turnOn: vi.fn(async () => true),
    fixPort: vi.fn(async () => {}), reload: vi.fn(),
    act: { connect: vi.fn(), copy: vi.fn(), remove: vi.fn(), openFolder: vi.fn() },
  } as unknown as AiAppsApi;
});
afterEach(() => vi.useRealTimers());

const show = (step: NextStep, extra = {}): void => {
  render(
    <NextCard
      step={step} view={null} setView={setView} api={api} config={{}} autopilot={null} line={null} canPractise
      patch={patch} onOpen={onOpen} onRunNow={onRunNow} {...extra}
    />,
  );
};
const bright = (): HTMLElement[] => [...document.querySelectorAll<HTMLElement>('[data-bright]')];
const press = async (name: string): Promise<void> => {
  fireEvent.click(screen.getByRole('button', { name }));
  await act(async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); });
};

const row = { ticker: 'T', title: 'Rain?', fairValueCents: 62, marketMidCents: null } as never;
it.each<[NextStep, RegExp, number]>([
  [{ kind: 'loading' }, /Checking/, 0],
  [{ kind: 'engineDown' }, /Press Restart at the top/, 0],
  [{ kind: 'serverOff' }, /switched off/, 1],
  [{ kind: 'portTaken' }, /Another program is in the way/, 1],
  [{ kind: 'tradingOff' }, /cannot trade/, 1],
  [{ kind: 'repair', app: 'cursor' }, /repair needed/, 1],
  [{ kind: 'pick' }, /Which AI do you use/, 1],
  [{ kind: 'paste', app: 'cursor', seen: false }, /Two things to do in Cursor/, 1],
  [{ kind: 'firstRun' }, /Your AI is working/, 0],
  [{ kind: 'firstForecast', row }, /Your AI says 62% yes. The market had no clear price/, 0],
  [{ kind: 'autopilotStuck', why: 'agentGone', detail: null }, /Its agent was deleted/, 1],
  [{ kind: 'autopilotStuck', why: 'agentOff', detail: null }, /Its agent is switched off/, 1],
  [{ kind: 'autopilotStuck', why: 'noKey', detail: null }, /needs a key/, 1],
  [{ kind: 'autopilotStuck', why: 'budget', detail: null }, /goes on tomorrow/, 0],
  [{ kind: 'autopilotStuck', why: 'failed', detail: 'Bad key.' }, /Bad key/, 1],
])('%j', (step, words, n) => {
  show(step);
  expect(document.body.textContent).toMatch(words);
  expect(bright()).toHaveLength(n);
});

describe('what the buttons do', () => {
  it('allowing trades means practice trades, never live', async () => {
    show({ kind: 'tradingOff' });
    await press('Allow practice trades');
    expect(patch.mock.calls).toEqual([[{ mcpTradeMode: 'paper' }]]);
  });
  it('turning the connection on writes nothing itself: the hook asks when live', async () => {
    show({ kind: 'serverOff' });
    await press('Turn it on');
    expect(api.turnOn).toHaveBeenCalledTimes(1);
    expect(patch).not.toHaveBeenCalled();
  });
  it('a write that fails is told', async () => {
    patch.mockRejectedValueOnce(new Error('disk full'));
    show({ kind: 'tradingOff' });
    await press('Allow practice trades');
    expect(toast.error).toHaveBeenCalled();
  });
  it('a stopped engine hides what the user had open', () => {
    show({ kind: 'engineDown' }, { view: { kind: 'setup' } });
    expect(screen.queryByText('setup')).toBeNull();
  });
});

describe('the message to paste', () => {
  const card = (p = {}): void => {
    render(<PasteCard app="cursor" seen={false} addedAt={Date.now()} live={false} canPractise onAddAgain={vi.fn()} onUseAnother={vi.fn()} {...p} />);
  };
  it('copies only on the button', async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    card();
    expect(writeText).not.toHaveBeenCalled();
    await press('Copy the message');
    expect(writeText.mock.calls[0]).toEqual([expect.stringContaining('record_forecasts')]);
    expect(screen.getByRole('button', { name: 'Copied' })).toBeTruthy();
  });
  it('helps after three silent minutes, not before', async () => {
    vi.useFakeTimers();
    card();
    expect(screen.queryByTestId('connect-late')).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(LATE_MS + 10); });
    expect(screen.getByTestId('connect-late')).toBeTruthy();
  });
  it('once the app was there, only the message is left; live says there are no orders in it', () => {
    card({ seen: true, live: true, canPractise: false });
    expect(document.body.textContent).toMatch(/Give Cursor \(Grok Build\) its first job/);
    expect(document.body.textContent).toMatch(/only asks for forecasts, not orders/);
    expect(document.body.textContent).toContain('Do not place any orders.');
  });
});
