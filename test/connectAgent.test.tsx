import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AiAppState } from '@shared/aiApps';

/** The connect screen, as a person meets it. */

const app = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn(), push: vi.fn() }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => app.value }));
vi.mock('../src/state/ToastProvider', () => ({ useToast: () => toast }));

const { ConnectAgent } = await import('../src/components/ConnectAgent');
const { useAiApps, moveServer, reconnectAll } = await import('../src/components/connect/useAiApps');
const { LATE_MS } = await import('../src/components/connect/AppRow');
const { AFTER_CONNECT } = await import('../src/components/connect/afterConnect');

let apps: AiAppState[] = [];
let update: ReturnType<typeof vi.fn>;
let openExternal: ReturnType<typeof vi.fn>;
let t: Record<string, ReturnType<typeof vi.fn>>;
const one = (id: AiAppState['id'], p: Partial<AiAppState> = {}): AiAppState =>
  ({ id, found: true, entry: 'none', addedAt: null, seenAt: null, ...p });

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  for (const f of Object.values(toast)) f.mockClear();
  app.value = {
    config: { mcpEnabled: true, mcpTradeMode: 'paper', accountMode: 'paper' },
    backend: { status: 'running' }, refresh: { state: vi.fn(async () => {}) },
  };
  apps = [one('cursor'), one('claude-desktop'), one('zed', { found: false })];
  update = vi.fn(async () => ({}));
  t = {
    mcpApps: vi.fn(async () => apps),
    mcpSeen: vi.fn(async () => ({ clients: [], now: Date.now() })),
    mcpConnectApp: vi.fn(async ({ client }: { client: string }) => {
      apps = apps.map((a) => (a.id === client ? { ...a, entry: 'current', addedAt: Date.now() } : a));
      return { ok: true, message: '' };
    }),
    mcpDisconnectApp: vi.fn(async () => ({ ok: true, message: '' })),
    mcpCopyConfig: vi.fn(async () => ({ ok: true })),
    mcpOpenConfigFolder: vi.fn(async () => ({ ok: true })),
    onMcpToolCall: vi.fn(() => () => {}),
    aiGuide: vi.fn(async () => ({ ok: true })),
  };
  openExternal = vi.fn(async () => {});
  (window as unknown as { krypt: unknown }).krypt = { terminal: t, config: { update }, app: { openExternal } };
});
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

const settle = async (): Promise<void> => { await act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); }); };
const connected = vi.fn();
function List(): JSX.Element { return <ConnectAgent api={useAiApps()} onAutopilot={vi.fn()} onConnected={connected} />; }
const show = async (): Promise<void> => { connected.mockClear(); render(<List />); await settle(); };
const row = (id: string): HTMLElement => screen.getByTestId(`ai-app-${id}`);
const press = async (el: HTMLElement, name: string): Promise<void> => {
  fireEvent.click(within(el).getByRole('button', { name })); await settle();
};

describe('connecting an AI app', () => {
  it('one click, then what to do next, then connected only once the app itself calls', async () => {
    await show();
    expect(screen.queryByTestId('ai-app-zed')).toBeNull();            // not on this computer
    await press(row('cursor'), 'Connect');
    expect(t.mcpConnectApp).toHaveBeenCalledWith({ client: 'cursor', agentId: 'default' });
    expect(row('cursor').textContent).toContain(AFTER_CONNECT.cursor.text);
    expect(row('cursor').textContent).not.toContain('Connected');
    expect(screen.queryByTestId('connect-late')).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(LATE_MS + 6_000); });
    expect(screen.getByTestId('connect-late')).toBeTruthy();

    // Another app, or this one as another agent, is not it.
    const call = t.onMcpToolCall.mock.calls[0][0] as (d: unknown) => void;
    act(() => { call({ client: 'claude-code 2', agentId: 'default' }); call({ client: 'cursor 1', agentId: 'sam' }); });
    expect(row('cursor').textContent).not.toContain('Connected');
    act(() => call({ client: 'cursor-vscode 1.0', agentId: 'default' }));
    expect(row('cursor').textContent).toContain('Connected.');
  });

  it('a sighting from before the entry was written does not count', async () => {
    apps = [one('cursor', { entry: 'current', addedAt: Date.now() })];
    t.mcpSeen.mockResolvedValue({ clients: [{ client: 'cursor 1', agentId: 'default', lastAt: Date.now() - 60_000 }] });
    await show();
    expect(row('cursor').textContent).toContain('Added.');
  });

  it('an entry the port or token left behind offers Repair, even if the app was seen before', async () => {
    apps = [one('cursor', { entry: 'stale', addedAt: 1, seenAt: 2 })];
    await show();
    expect(row('cursor').textContent).toContain('Out of date');
    await press(row('cursor'), 'Repair');
    expect(t.mcpConnectApp).toHaveBeenCalledTimes(1);
  });

  it('a refusal says why, and nothing claims to be added', async () => {
    t.mcpConnectApp.mockResolvedValue({ ok: false, message: 'Could not listen on 127.0.0.1:47821' });
    await show();
    await press(row('cursor'), 'Connect');
    expect(toast.push).toHaveBeenCalledWith('Could not listen on 127.0.0.1:47821', 'error', 12_000);
    expect(connected).not.toHaveBeenCalled();
    expect(within(row('cursor')).getByRole('button', { name: 'Connect' })).toBeTruthy();
  });

  it('Connect all asks once, then does them one after the other', async () => {
    const ask = vi.spyOn(window, 'confirm').mockReturnValue(true);
    await show();
    await press(document.body, 'Connect all 2');
    expect(ask).toHaveBeenCalledTimes(1);
    expect(ask.mock.calls[0][0]).toMatch(/Connect Claude Desktop, Cursor \(Grok Build\)\?/);
    expect(t.mcpConnectApp.mock.calls.map((c) => c[0].client)).toEqual(['claude-desktop', 'cursor']);
    expect(connected).toHaveBeenCalledWith(['claude-desktop', 'cursor']);
  });
});

describe('money', () => {
  it.each([true, false])('live trading is asked about first (server on: %s), and No changes nothing', async (mcpEnabled) => {
    app.value = { ...app.value, config: { mcpEnabled, mcpTradeMode: 'live' } };
    const ask = vi.spyOn(window, 'confirm').mockReturnValue(false);
    await show();
    await press(row('cursor'), 'Connect');
    expect(ask.mock.calls[0][0]).toMatch(/REAL-money/);
    expect(update).not.toHaveBeenCalled();
    expect(t.mcpConnectApp).not.toHaveBeenCalled();
  });

  it('switches the connection on and never touches the trade mode', async () => {
    app.value = { ...app.value, config: { mcpEnabled: false, mcpTradeMode: 'off' } };
    await show();
    await press(row('cursor'), 'Connect');
    expect(update.mock.calls).toEqual([[{ mcpEnabled: true }]]);
  });

  it('says it when agents are live', async () => {
    app.value = { ...app.value, config: { mcpEnabled: true, mcpTradeMode: 'live' } };
    await show();
    expect(screen.getByTestId('connect-live-note').textContent).toMatch(/can spend real money/);
  });
});

describe('without a listed app', () => {
  it('copies a plain config, and hands the guide to any AI chat', async () => {
    apps = [one('cursor', { found: false })];
    await show();
    expect(screen.getByText(/No AI app that can connect was found here/)).toBeTruthy();
    await press(document.body, 'Copy config');
    expect(t.mcpCopyConfig).toHaveBeenCalledWith({ client: 'other', agentId: 'default' });
    await press(document.body, 'Copy the guide');
    expect(t.aiGuide).toHaveBeenCalledWith('clipboard');
    expect(screen.getByTestId('connect-autopilot-setup')).toBeTruthy();
  });
});

describe('the list', () => {
  it('shows three, the best known first, and one bright button', async () => {
    apps = [one('warp'), one('cursor'), one('claude-code'), one('codex'), one('claude-desktop')];
    await show();
    const names = () => screen.getAllByRole('listitem').map((x) => x.getAttribute('data-testid'));
    expect(names()).toEqual(['ai-app-claude-desktop', 'ai-app-codex', 'ai-app-claude-code']);
    await press(document.body, 'Show 2 more');
    expect(names()).toEqual(['ai-app-claude-desktop', 'ai-app-codex', 'ai-app-claude-code', 'ai-app-cursor', 'ai-app-warp']);
    expect(screen.getByRole('button', { name: 'Connect all 5' })).toBeTruthy();
  });
});

describe('Kip Agent', () => {
  it('is the first row, says why, and has the one bright button', async () => {
    apps = [one('cursor'), one('claude-code'), one('claude-desktop'), one('krypt-agent')];
    await show();
    const names = screen.getAllByRole('listitem').map((x) => x.getAttribute('data-testid'));
    expect(names[0]).toBe('ai-app-krypt-agent');
    expect(row('krypt-agent').textContent).toContain('Recommended');
    expect(within(row('krypt-agent')).getByTestId('connect-recommended-why')).toBeTruthy();
    expect(screen.queryByTestId('connect-recommended')).toBeNull();
    await press(row('krypt-agent'), 'Connect');
    expect(t.mcpConnectApp).toHaveBeenCalledWith({ client: 'krypt-agent', agentId: 'default' });
    expect(connected).toHaveBeenCalledWith(['krypt-agent']);
  });

  it('that is not on this computer is offered with a link, and nothing is connected by it', async () => {
    await show();
    const strip = screen.getByTestId('connect-recommended');
    expect(strip.textContent).toContain('Kip Agent');
    expect(strip.textContent).toContain('Recommended');
    await press(strip, 'Get Kip Agent');
    expect(openExternal).toHaveBeenCalledWith('https://krypt.cc/kip');
    expect(t.mcpConnectApp).not.toHaveBeenCalled();
  });

  it("runs Claude Code's engine: that name connects its row, and not Claude Code's", async () => {
    apps = [one('krypt-agent', { entry: 'current', addedAt: Date.now() - 1_000 }), one('claude-code')];
    await show();
    const call = t.onMcpToolCall.mock.calls[0][0] as (d: unknown) => void;
    act(() => call({ client: 'claude-code 2.1', agentId: 'default' }));
    expect(row('krypt-agent').textContent).toContain('Connected.');
    expect(row('claude-code').textContent).not.toContain('Connected');
  });

  it('removing it says Claude Code loses the entry too', async () => {
    apps = [one('krypt-agent', { entry: 'current', addedAt: Date.now() - 1_000, seenAt: Date.now() })];
    const ask = vi.spyOn(window, 'confirm').mockReturnValue(false);
    await show();
    await press(row('krypt-agent'), 'More');
    await press(row('krypt-agent'), 'Remove');
    expect(ask.mock.calls[0][0]).toContain('Claude Code reads the same settings');
    expect(t.mcpDisconnectApp).not.toHaveBeenCalled();
  });
});

describe('another program has our port', () => {
  const now = async (): Promise<void> => {};
  it('tries three others, takes the one that works, and puts the old one back if none does', async () => {
    let port = 0;
    update.mockImplementation(async (p: { mcpPort: number }) => { port = p.mcpPort; return {}; });
    t.mcpSeen.mockImplementation(async () => ({ clients: [], server: { running: port === 47823, error: null }, now: 0 }));
    expect(await moveServer(47821, now)).toBe(47823);
    t.mcpSeen.mockImplementation(async () => ({ clients: [], server: { running: false, error: 'taken' }, now: 0 }));
    expect(await moveServer(47821, now)).toBeNull();
    expect(port).toBe(47821);
    expect(update.mock.calls.map((c) => c[0].mcpPort)).toEqual([47822, 47823, 47822, 47823, 47824, 47821]);
  });

  it('gives every connected app of every agent the new address, and no other', async () => {
    apps = [one('cursor', { entry: 'stale' }), one('zed')];
    expect(await reconnectAll(['default', 'sam'])).toEqual([]);
    expect(t.mcpConnectApp.mock.calls.map((c) => c[0])).toEqual([
      { client: 'cursor', agentId: 'default' }, { client: 'cursor', agentId: 'sam' }]);
  });
});
