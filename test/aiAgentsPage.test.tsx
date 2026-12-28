import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { TraderConfig } from '@shared/types';

/** The page as a whole: what must stay true about real money and dead ends
 *  whatever the parts do. The parts have their own tests. */
const app = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => app.value }));
vi.mock('../src/components/connect/useAiApps', () => ({ useAiApps: () => ({ apps: [], busy: null, live: true, reload: vi.fn() }) }));
vi.mock('../src/components/GoLivePanel', () => ({ GoLivePanel: () => null }));
vi.mock('../src/components/GuideVideo', () => ({ GuideVideoButton: () => null }));

const agent = (p: object) => ({ id: 'default', name: 'Default', emoji: 'x', color: '#fff', guide: '', enabled: true, mode: 'live', rules: {}, ...p });
let mode: 'paper' | 'live';
const update = vi.fn();
const qa = (id: string) => document.querySelector(`[data-qa="${id}"]`);

(globalThis as { ResizeObserver?: unknown }).ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} };

beforeEach(() => {
  vi.useFakeTimers();
  mode = 'live';
  update.mockReset();
  const status = () => Promise.resolve({ env: 'production', pending: [], tools: [], agents: [{ id: 'default', effectiveMode: mode, serverName: 'krypt-trader' }] });
  (window as unknown as { krypt: unknown }).krypt = {
    config: { update },
    terminal: new Proxy({ mcpStatus: status } as Record<string, unknown>, {
      get: (t, k: string) => t[k] ?? (k.startsWith('on') ? () => () => {} : () => Promise.resolve(null)),
    }),
  };
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

async function show(config: object) {
  const set = (c: object) => {
    app.value = { config: c as Partial<TraderConfig>, backend: { status: 'running' }, refresh: { state: async () => {}, backend: async () => {} } };
  };
  set(config);
  const { AiAgentsPage } = await import('../src/pages/AiAgents');
  const { ToastProvider } = await import('../src/state/ToastProvider');
  const ui = () => <ToastProvider><AiAgentsPage /></ToastProvider>;
  const { rerender } = render(ui());
  await act(async () => { await vi.advanceTimersByTimeAsync(100); });
  return { change: (c: object) => { set(c); rerender(ui()); } };
}

it('an unconfirmed "Back to paper" keeps a red bar until the engine says paper', async () => {
  const config = { accountMode: 'live', mcpEnabled: true, mcpTradeMode: 'live', mcpAgents: [agent({})] };
  const page = await show(config);
  update.mockRejectedValue(new Error("Error invoking remote method 'config:update': Error: [unconfirmed] Saved, but the engine did not confirm it."));
  fireEvent.click(screen.getByText('Back to paper'));
  await act(async () => { await vi.advanceTimersByTimeAsync(100); });
  page.change({ ...config, mcpTradeMode: 'paper' });
  expect(qa('live-bar')).toBeNull();
  expect(qa('live-unsure')?.textContent).toContain('Agents may still be LIVE');
  mode = 'paper';
  await act(async () => { await vi.advanceTimersByTimeAsync(6_000); });
  expect(qa('live-unsure')).toBeNull();
}, 30_000);

it('an only agent that is switched off can be switched on again', async () => {
  await show({ accountMode: 'paper', mcpTradeMode: 'paper', mcpAgents: [agent({ mode: 'paper', enabled: false })] });
  expect(screen.getByRole('switch', { name: /on\/off/ })).toBeTruthy();
}, 30_000);
