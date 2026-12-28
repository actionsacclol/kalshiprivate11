import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AccountSnapshot, BotPosition, TraderConfig } from '@shared/types';
import { agentExportJson, defaultAgent, type McpAgent } from '@shared/agents';
import { AGENT_TEMPLATES } from '../src/utils/agentTemplates';

/**
 * The pre-release UX fixes, as a person would meet them: an unknown balance
 * is a dash, every position says which book it is in, deleting the agent
 * Autopilot runs as switches Autopilot off, an app that never calls back
 * gets a hint, the trade ticket says which mode it was priced in, and a
 * crashed setup screen still lets you in.
 */

const app = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn(), push: vi.fn() }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => app.value }));
vi.mock('../src/state/ToastProvider', () => ({ useToast: () => toast }));

const flush = async (): Promise<void> => { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); };

const snap = (p: Partial<AccountSnapshot> = {}): AccountSnapshot => ({
  cashUsd: 0, portfolioUsd: 0, totalUsd: 0, startBankrollUsd: 1.18, roiPct: -100,
  realizedPnlUsd: 0, unrealizedPnlUsd: 0, openCostUsd: 0, feesUsd: 0, wins: 0, losses: 0, winRate: 0,
  pendingCount: 0, openCount: 0, resolvedCount: 0, totalOpened: 0, accountMode: 'live',
  byEnv: { paper: { wins: 0, losses: 0, realizedPnl: 0 }, production: { wins: 0, losses: 0, realizedPnl: 0 } },
  alltimePnlUsd: -1.18, alltimeBaselineUsd: 1.18, sessionPnlUsd: -1.18, sessionBaselineUsd: 1.18, sessionRoiPct: -100,
  ...p,
});

const pos = (p: Partial<BotPosition>): BotPosition => ({
  id: 1, signalSource: 'whale', signalId: 1, ticker: 'KXA-1', eventTicker: 'KXA', title: 'A market',
  category: 'x', direction: 'yes', action: 'buy', targetContracts: 1, limitPriceCents: 50, filledContracts: 1,
  avgFillPriceCents: 50, costUsd: 0.5, feesUsd: 0, clientOrderId: 'c', kalshiOrderId: null, status: 'filled',
  confidence: 60, edgePts: 6, signalPriceCents: 50, resolved: false, outcomeCorrect: null, settlementUsd: null,
  pnlUsd: null, markPriceCents: null, livePnlUsd: null, balanceBeforeUsd: null, kalshiEnv: 'paper',
  createdAt: new Date().toISOString(), lastUpdated: new Date().toISOString(), resolvedAt: null, error: null,
  ...p,
});

beforeAll(() => {
  // jsdom has no layout or canvas; the glass switches only need these to exist.
  (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  };
  HTMLCanvasElement.prototype.getContext = (() => null) as never;
  const g = globalThis as unknown as { CSS?: { escape?: (s: string) => string } };
  g.CSS = { ...(g.CSS ?? {}), escape: (s: string) => s.replace(/[^\w-]/g, (c) => `\\${c}`) };
});

beforeEach(() => {
  for (const f of Object.values(toast)) f.mockClear();
  (window as unknown as { krypt: unknown }).krypt = {
    data: {
      pnlSeries: vi.fn(async () => []),
      positions: vi.fn(async () => { throw new Error('backend down'); }),
    },
    backend: { runOnce: vi.fn() },
    trading: { cancelAllOpen: vi.fn() },
    terminal: {
      onMcpToolCall: vi.fn(() => () => {}),
      mcpSeen: vi.fn(async () => ({ clients: [] })),
      agentsClosePaper: vi.fn(async () => ({ closed: 2 })),
      preview: vi.fn(async () => ({ blockers: [], warnings: [], costUsd: 0.5, feeUsd: 0.01, totalUsd: 0.51, maxPayoutUsd: 1, breakevenProb: 0.5, maxProfitUsd: null, restingBestCents: null, marketableNow: false })),
      submit: vi.fn(),
    },
    config: { update: vi.fn(async () => ({})) },
    state: { acceptDisclaimer: vi.fn(async () => ({ ok: true })) },
    app: { openExternal: vi.fn() },
  };
});
afterEach(() => { vi.useRealTimers(); });

describe('an unknown balance is a dash (QA: "All-time P&L −$1.18" with no key)', () => {
  it('Dashboard: Live with no key shows no balance and computes no P&L from it', async () => {
    app.value = {
      account: snap(), scannerStats: { whales: { total: 3, sent: 0, resolved: 0, winRate: 0 }, momentum: { total: 0, sent: 0, resolved: 0, winRate: 0 }, marketsTracked: 0, lastWhaleScanAt: null, lastMomentumScanAt: null, lastTradeScanAt: null },
      signals: [], positions: [], backend: { status: 'running', authOk: false },
      credentialsAll: { current: 'paper', production: { env: 'production', hasApiKey: false, hasRsaKey: false, apiKeyPreview: '', fingerprint: '' } },
      config: { accountMode: 'live', enableTrading: false, maxOpenPositions: 25 },
    };
    const { DashboardPage } = await import('../src/pages/Dashboard');
    render(<DashboardPage onNav={vi.fn()} />);
    await flush();
    const text = document.body.textContent ?? '';
    expect(text).not.toContain('-$1.18');
    expect(text).not.toContain('$0.00');
    expect(text).toMatch(/No Kalshi key saved/);
    // Hit rate over zero settled whale signals: a dash, not 0.0%.
    expect(screen.getByText('Whale wins').nextSibling?.textContent).toBe('—');
    // The first import of the Dashboard pulls its whole page graph; under a
    // parallel `test:all` (pytest saturating the CPU) that alone passed 5s.
  }, 30_000);

  it('Sidebar wallet and top bar say unknown while the engine is down', async () => {
    app.value = {
      account: null, config: { accountMode: 'paper' }, backend: { status: 'stopped', authOk: false },
      credentialsAll: null, refresh: { account: vi.fn(), backend: vi.fn() },
    };
    const { TopBar } = await import('../src/components/TopBar');
    render(<TopBar />);
    expect(document.body.textContent).not.toContain('$0.00');
    expect(screen.getByText('Balance').nextSibling?.textContent).toBe('—');
  });
});

describe('Positions: one book at a time, every row says which', () => {
  it('defaults to the current book and badges rows; All books shows both, labelled', async () => {
    app.value = {
      positions: [
        pos({ id: 1, kalshiEnv: 'paper', title: 'Paper thing' }),
        pos({ id: 2, kalshiEnv: 'production', title: 'Real thing' }),
      ],
      refresh: { positions: vi.fn(), account: vi.fn() },
      config: { accountMode: 'paper' },
    };
    const { PositionsPage } = await import('../src/pages/Positions');
    render(<PositionsPage />);
    await flush();
    expect(screen.queryByText('Real thing')).toBeNull();
    expect(screen.getByText('Paper thing')).toBeTruthy();
    expect(screen.getAllByTestId('position-book').map((b) => b.textContent)).toEqual(['PAPER']);
    // Open rows say "open", never "live".
    const row = screen.getByText('Paper thing').closest('tr')!;
    expect(within(row).queryByText('live')).toBeNull();
    expect(within(row).getByText('open')).toBeTruthy();

    fireEvent.click(screen.getByTestId('positions-book-all'));
    await flush();
    expect(screen.getAllByTestId('position-book').map((b) => b.textContent).sort()).toEqual(['LIVE', 'PAPER']);
    // Manual is a source filter now.
    expect(screen.getByText('Manual')).toBeTruthy();
  });
});

describe('agents', () => {
  const sam = { ...defaultAgent('paper'), id: 'sam', name: 'Sports Sam' };
  const q = <T extends HTMLElement>(name: string): T => document.querySelector(`[data-qa="${name}"]`) as T;
  type Extra = Partial<Parameters<typeof import('../src/components/agents/AgentsSection').AgentsSection>[0]>;
  const show = async (config: Partial<TraderConfig>, extra: Extra = {}) => {
    const patch = vi.fn(async (_p: Record<string, unknown>) => {});
    app.value = { config, backend: { status: 'running' }, refresh: { state: vi.fn(async () => {}) } };
    const { AgentsSection } = await import('../src/components/agents/AgentsSection');
    const props = {
      config, status: null, board: null, activity: null, patch, autopilot: null,
      lineOf: () => ({ text: 'Not connected yet.' }), onConnectApp: vi.fn(), onRunNow: vi.fn(), onPauseAutopilot: vi.fn(), ...extra,
    };
    render(<AgentsSection {...props} />);
    return props.patch as typeof patch;
  };
  const statusOf = (id: string, effectiveMode: 'off' | 'paper' | 'live', serverName: string) => ({
    agents: [{ id, hasToken: true, effectiveMode, serverName, spentTodayUsd: 0, lastSeenAt: null, calls: 0, clients: [] }],
  }) as never;
  const clipboard = (): ReturnType<typeof vi.fn> => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    return writeText;
  };
  const saved = (patch: ReturnType<typeof vi.fn>) => (patch.mock.calls[0][0] as { mcpAgents: McpAgent[] }).mcpAgents;

  it('deleting the agent Autopilot runs as turns Autopilot off, and can close its paper positions', async () => {
    const config = {
      accountMode: 'paper', mcpTradeMode: 'paper', mcpAgents: [defaultAgent('paper'), sam],
      autopilotAgentId: 'sam', autopilotEnabled: true,
    } as Partial<TraderConfig>;
    const patch = await show(config, {
      activity: { paperByAgent: { sam: { agentId: 'sam', realizedUsd: 0, unrealizedUsd: 0, openPositions: 2, fills: 3 } }, orders: [] } as never,
    });
    // A row with no scoreboard row shows dashes, not counted zeros.
    const card = document.querySelector('[data-qa="agent-card-sam"]') as HTMLElement;
    expect(within(card).getByText('Forecasts').nextSibling?.textContent).toBe('—');

    fireEvent.click(q('agent-more-sam'));
    fireEvent.click(q('agent-delete-sam'));
    expect(screen.getByText(/Autopilot will be switched off/)).toBeTruthy();
    fireEvent.click(within(document.querySelector('[data-qa="agent-close-paper"]') as HTMLElement).getByRole('checkbox'));
    const dialog = screen.getByText(/Autopilot will be switched off/).closest('[role="dialog"]') as HTMLElement ?? document.body;
    const del = within(dialog).getAllByRole('button', { name: 'Delete' });
    fireEvent.click(del[del.length - 1]);
    await flush();
    const k = (window as unknown as { krypt: { terminal: Record<string, ReturnType<typeof vi.fn>> } }).krypt;
    expect(k.terminal.agentsClosePaper).toHaveBeenCalledWith({ agentId: 'sam' });
    expect(patch).toHaveBeenCalledTimes(1);
    const sent = (patch.mock.calls[0] as unknown[])[0] as Record<string, unknown>;
    expect(sent.autopilotEnabled).toBe(false);
    expect((sent.mcpAgents as { id: string }[]).map((a) => a.id)).toEqual(['default']);
  });

  it('an agent set to live shows Paper while the app is in Paper', async () => {
    const liveSam = { ...sam, mode: 'live' as const };
    const config = { accountMode: 'paper', mcpTradeMode: 'live', mcpAgents: [defaultAgent('paper'), liveSam] } as Partial<TraderConfig>;
    await show(config);
    const card = document.querySelector('[data-qa="agent-card-sam"]') as HTMLElement;
    expect(within(card).queryByText('Live')).toBeNull();
    expect(within(card).getByTitle(/trades paper until the app is Live/).textContent).toMatch(/^Paper/);
  });

  it('paper P&L: not loaded is a dash, no fills is words, an unmarked position is a dash', async () => {
    const config = { accountMode: 'paper', mcpTradeMode: 'paper', mcpAgents: [defaultAgent('paper'), sam] } as Partial<TraderConfig>;
    const pnl = (id: string): string | null | undefined =>
      within(q(`agent-card-${id}`)).getByText('Paper P&L').nextSibling?.textContent;
    await show(config);
    expect(pnl('sam')).toBe('—');
    cleanup();
    await show(config, {
      activity: { orders: [], paperByAgent: {
        default: { agentId: 'default', realizedUsd: 0, unrealizedUsd: 0, openPositions: 0, fills: 0 },
        sam: { agentId: 'sam', realizedUsd: 2, unrealizedUsd: null, openPositions: 1, fills: 1 },
      } } as never,
    });
    expect(pnl('default')).toBe('No trades yet');
    expect(pnl('sam')).toBe('—');
  });

  it('a switch-off that did not save says the agent is still on', async () => {
    const patch = await show({ accountMode: 'paper', mcpTradeMode: 'paper', mcpAgents: [defaultAgent('paper'), sam] }, {
      patch: vi.fn(async () => { throw new Error('disk full'); }),
    });
    fireEvent.click(screen.getByRole('switch', { name: 'Sports Sam on/off' }));
    await flush();
    expect(patch).toHaveBeenCalledTimes(1);
    expect(toast.error).toHaveBeenCalledWith('Sports Sam is still on. That did not save. Try again.');
    expect(toast.push).not.toHaveBeenCalled();
  });

  it('a switch-off the engine did not confirm never says "try again": that would switch it on', async () => {
    await show({ accountMode: 'live', mcpTradeMode: 'live', mcpAgents: [defaultAgent('paper'), { ...sam, mode: 'live' }] }, {
      patch: vi.fn(async () => { throw new Error('[unconfirmed] Saved, but the engine did not confirm it.'); }),
    });
    fireEvent.click(screen.getByRole('switch', { name: 'Sports Sam on/off' }));
    await flush();
    expect(toast.error).not.toHaveBeenCalled();
    expect(toast.push).toHaveBeenCalledWith('Saved, but the engine did not confirm it.', 'error', 15_000);
  });

  it('the message offers a practice order only to an agent that is on paper', async () => {
    const live = { accountMode: 'live', mcpTradeMode: 'live', mcpAgents: [defaultAgent('paper'), { ...sam, mode: 'live' }] } as Partial<TraderConfig>;
    const writeText = clipboard();
    const copied = async (id: string): Promise<string> => {
      fireEvent.click(q(`agent-copy-${id}`));
      await flush();
      return (writeText.mock.calls.at(-1) as string[])[0];
    };
    await show(live, { status: statusOf('sam', 'live', 'krypt-trader-sports-sam-sam') });
    expect(await copied('default')).toContain('one practice order');
    expect(await copied('sam')).toContain('Do not place any orders.');
    expect(await copied('sam')).toContain('Use krypt-trader-sports-sam-sam.');
    cleanup();
    // Just went live, and the engine's status is still the old one.
    await show(live, { status: statusOf('sam', 'paper', 'krypt-trader-sports-sam-sam') });
    expect(await copied('sam')).toContain('Do not place any orders.');
    cleanup();
    // Agent trading off: no orders either.
    await show({ ...live, mcpTradeMode: 'off' });
    expect(await copied('default')).toContain('Do not place any orders.');
    // Its name in the app is not known yet: Default's would make it work as Default.
    expect(q<HTMLButtonElement>('agent-copy-sam').disabled).toBe(true);
  });

  it("Autopilot's agent gets Run now and Pause; nothing in the list is a bright button", async () => {
    const onRunNow = vi.fn();
    const onPauseAutopilot = vi.fn();
    await show({ accountMode: 'paper', mcpTradeMode: 'paper', autopilotEnabled: true, mcpAgents: [defaultAgent('paper'), sam] }, { onRunNow, onPauseAutopilot });
    fireEvent.click(q('agent-run-default'));
    fireEvent.click(q('agent-pause-default'));
    expect(onRunNow).toHaveBeenCalledTimes(1);
    expect(onPauseAutopilot).toHaveBeenCalledTimes(1);
    expect(q('agent-copy-default')).toBeNull();
    expect(q('agent-run-sam')).toBeNull();
    expect(document.querySelector('.glass-btn-primary, .krypt-btn-primary')).toBeNull();
  });

  it('Create makes one agent on paper at once, with a name of its own, and opens Connect', async () => {
    const t = (window as unknown as { krypt: { terminal: Record<string, unknown> } }).krypt.terminal;
    let apps = [{ id: 'cursor', found: true, entry: 'none', addedAt: null as number | null, seenAt: null }];
    t.mcpApps = vi.fn(async () => apps);
    t.mcpConnectApp = vi.fn(async () => {
      apps = [{ ...apps[0], entry: 'current', addedAt: Date.now() }];
      return { ok: true, message: '' };
    });
    const first = AGENT_TEMPLATES[0];
    const taken = { ...sam, name: first.name };
    const patch = await show({ accountMode: 'live', mcpTradeMode: 'live', mcpEnabled: true, mcpAgents: [defaultAgent('live'), taken] });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    fireEvent.click(q('agent-new'));
    fireEvent.click(q('template-continue'));
    fireEvent.click(q('template-continue'));
    await flush();
    expect(patch).toHaveBeenCalledTimes(1);
    const list = saved(patch);
    expect(list).toHaveLength(3);
    expect(list[2]).toMatchObject({ name: `${first.name} 2`, mode: 'paper', enabled: true, guide: first.guide });
    expect(list[0].mode).toBe('live');
    expect(q('agent-editor')).toBeNull();
    expect(q('agent-connect-modal').textContent).toContain(`Connect ${first.name} 2`);
  });

  it('after a connect, the window shows what to do next in that app', async () => {
    const t = (window as unknown as { krypt: { terminal: Record<string, unknown> } }).krypt.terminal;
    let apps = [{ id: 'cursor', found: true, entry: 'none', addedAt: null as number | null, seenAt: null }];
    t.mcpApps = vi.fn(async () => apps);
    t.mcpConnectApp = vi.fn(async () => {
      apps = [{ ...apps[0], entry: 'current', addedAt: Date.now() }];
      return { ok: true, message: '' };
    });
    await show({ accountMode: 'paper', mcpTradeMode: 'paper', mcpEnabled: true, mcpAgents: [defaultAgent('paper'), sam] },
      { status: statusOf('sam', 'paper', 'krypt-trader-sports-sam-sam') });
    fireEvent.click(q('agent-more-sam'));
    fireEvent.click(q('agent-connect-sam'));
    await flush();
    expect(screen.queryByTestId('paste-card')).toBeNull();
    fireEvent.click(within(screen.getByTestId('ai-app-cursor')).getByRole('button', { name: 'Connect' }));
    await flush(); await flush(); await flush();
    expect(t.mcpConnectApp).toHaveBeenCalledWith({ client: 'cursor', agentId: 'sam' });
    expect(screen.getByTestId('paste-card').textContent).toContain('Use krypt-trader-sports-sam-sam.');
    fireEvent.click(screen.getByRole('button', { name: 'Use another AI' }));
    expect(screen.queryByTestId('paste-card')).toBeNull();
    expect(screen.getByTestId('ai-app-cursor')).toBeTruthy();
  });

  it('a template that did not save keeps the window open and connects nothing', async () => {
    await show({ accountMode: 'paper', mcpTradeMode: 'paper', mcpAgents: [defaultAgent('paper')] },
      { patch: vi.fn(async () => { throw new Error('disk full'); }) });
    fireEvent.click(q('agent-new'));
    fireEvent.click(q('template-continue'));
    await flush();
    expect(toast.error).toHaveBeenCalledWith('disk full');
    expect(q('agent-templates')).toBeTruthy();
    expect(q('agent-connect-modal')).toBeNull();
  });

  it('Blank and Import open the editor and save nothing by themselves', async () => {
    const patch = await show({ accountMode: 'paper', mcpTradeMode: 'paper', mcpAgents: [defaultAgent('paper')] });
    fireEvent.click(q('agent-new'));
    fireEvent.click(screen.getByTestId('template-blank'));
    fireEvent.click(q('template-continue'));
    expect(q('agent-editor')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    fireEvent.click(q('agent-new'));
    fireEvent.click(q('agent-import'));
    fireEvent.change(q('agent-import-json'), { target: { value: agentExportJson({ ...sam, mode: 'live' }) } });
    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    expect(q('agent-editor').textContent).toContain('This agent uses practice money.');
    expect(patch).not.toHaveBeenCalled();
  });

  it('the editor can take real money away but never give it, and saving keeps what it is', async () => {
    const config = { accountMode: 'live', mcpTradeMode: 'live', mcpAgents: [defaultAgent('paper'), { ...sam, mode: 'live' }] } as Partial<TraderConfig>;
    const patch = await show(config);
    fireEvent.click(q('agent-edit-sam'));
    expect(q('agent-mode').textContent).toBe('This agent is set to Live: it can spend real money when agent trading is live.');
    expect(within(q('agent-editor')).queryByRole('button', { name: 'Paper' })).toBeNull();
    fireEvent.change(q('agent-name'), { target: { value: 'Sam Two' } });
    fireEvent.click(q('agent-save'));
    await flush();
    expect(saved(patch).map((a) => [a.id, a.name, a.mode])).toEqual([['default', 'Default', 'paper'], ['sam', 'Sam Two', 'live']]);
    cleanup();
    const again = await show(config);
    fireEvent.click(q('agent-edit-sam'));
    fireEvent.click(q('agent-to-paper'));
    fireEvent.click(q('agent-save'));
    await flush();
    expect(saved(again).map((a) => [a.id, a.mode])).toEqual([['default', 'paper'], ['sam', 'paper']]);
    cleanup();
    await show(config);
    fireEvent.click(q('agent-edit-default'));
    expect(document.querySelector('[data-qa="agent-to-paper"]')).toBeNull();
  });
});

describe('TradeTicket sends the mode it was priced under', () => {
  it('expectMode rides on preview and submit; a mismatch says the app switched', async () => {
    app.value = { config: { accountMode: 'paper' } };
    const k = (window as unknown as { krypt: { terminal: Record<string, ReturnType<typeof vi.fn>> } }).krypt;
    k.terminal.submit.mockRejectedValueOnce(new Error("Error invoking remote method 'terminal:submit': Error: [mode_mismatch] The app is Live now."));
    const { TradeTicket } = await import('../src/components/terminal/TradeTicket');
    render(<TradeTicket
      market={{ ticker: 'KXA-1', title: 'A' } as never}
      book={{ yesAsk: 40, yesBid: 38 } as never}
      position={null} onDone={vi.fn()} />);
    await act(async () => { await new Promise((r) => setTimeout(r, 300)); });
    expect(k.terminal.preview).toHaveBeenCalled();
    expect(k.terminal.preview.mock.calls.at(-1)?.[0]).toMatchObject({ ticker: 'KXA-1', expectMode: 'paper' });
    fireEvent.click(screen.getByRole('button', { name: /Buy 1 YES/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await flush();
    expect(k.terminal.submit.mock.calls[0][0]).toMatchObject({ expectMode: 'paper' });
    expect(toast.push).toHaveBeenCalledWith('The app switched to Paper — check the ticket again.', 'warn', 9000);
    expect(toast.error).not.toHaveBeenCalled();
  });
});

describe('setup that crashes still lets you in', () => {
  it('first run: "Accept and skip setup" records the disclaimer and closes', async () => {
    vi.doMock('../src/pages/Onboarding', () => ({
      OnboardingModal: () => { throw new Error('boom'); },
    }));
    vi.resetModules();
    const { GuideHost } = await import('../src/components/tour/GuideHost');
    const err = vi.spyOn(console, 'error').mockImplementation(() => {});
    render(<GuideHost needsOnboarding setPage={vi.fn()}><div>app</div></GuideHost>);
    expect(screen.getByTestId('setup-crash')).toBeTruthy();
    expect(screen.getByText('app')).toBeTruthy();
    fireEvent.click(screen.getByTestId('setup-crash-skip'));
    await flush();
    const k = (window as unknown as { krypt: { state: { acceptDisclaimer: ReturnType<typeof vi.fn> } } }).krypt;
    expect(k.state.acceptDisclaimer).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('setup-crash')).toBeNull();
    err.mockRestore();
    vi.doUnmock('../src/pages/Onboarding');
  });
});
