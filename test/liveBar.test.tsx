import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { TraderConfig } from '@shared/types';
import { defaultAgent } from '@shared/agents';
import { backToPaperPatch } from '../src/utils/goLive';

/** The red bar: who can spend real money, how much, and the way back. */

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn(), push: vi.fn() }));
vi.mock('../src/state/ToastProvider', () => ({ useToast: () => toast }));

const { LiveBar } = await import('../src/components/agents/LiveBar');

beforeAll(() => {
  (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  };
  HTMLCanvasElement.prototype.getContext = (() => null) as never;
});
beforeEach(() => { for (const f of Object.values(toast)) f.mockClear(); });

const sam = { ...defaultAgent('live'), id: 'sam', name: 'Sports Sam' };
const cfg = (p: Partial<TraderConfig> = {}): Partial<TraderConfig> => ({
  accountMode: 'live', mcpTradeMode: 'live', mcpEnabled: true, mcpDailySpendUsd: 20,
  mcpAgents: [defaultAgent('paper'), sam], ...p,
});
const show = (c: Partial<TraderConfig> | null, back = vi.fn(async () => {})) => {
  render(<LiveBar config={c} onBackToPaper={back} />);
  return back;
};
const bar = (): HTMLElement | null => document.querySelector('[data-qa="live-bar"]');
const button = (): HTMLButtonElement => document.querySelector('[data-qa="live-bar-back-to-paper"]')!;
const settle = async (): Promise<void> => { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); };

describe('the LIVE bar', () => {
  it('says who can spend and how much a day, and names nobody on paper', () => {
    show(cfg());
    expect(screen.getByText('LIVE: agents can spend real money')).toBeTruthy();
    expect(bar()!.textContent).toContain('Sports Sam. Up to $20.00 a day.');
    expect(bar()!.textContent).not.toContain('Default');
    expect(bar()!.textContent).toContain('Each order waits for your OK.');
  });

  it('shows the enforced cap when the config has none', () => {
    show(cfg({ mcpDailySpendUsd: undefined }));
    expect(bar()!.textContent).toContain('Up to $100.00 a day.');
  });

  it('says so when orders go out without asking, and when Autopilot is on', () => {
    show(cfg({ mcpLiveApproval: false, autopilotEnabled: true }));
    expect(bar()!.textContent).toContain('Orders are sent without asking you.');
    expect(bar()!.textContent).toContain('Autopilot is on.');
  });

  it('with only Autopilot running, names only the agent it runs as', () => {
    show(cfg({
      mcpEnabled: false, autopilotEnabled: true, autopilotAgentId: 'sam',
      mcpAgents: [defaultAgent('live'), sam],
    }));
    expect(bar()!.textContent).toContain('Sports Sam. Up to');
    expect(bar()!.textContent).not.toContain('Default');
  });

  it('stays up when nothing can reach the app: the next AI connected can spend', () => {
    show(cfg({ mcpEnabled: false, autopilotEnabled: false }));
    expect(bar()!.textContent).toContain(
      'Sports Sam. Nothing is connected right now, but the first AI you connect can spend.');
  });

  it('is not there in Paper, with agent trading on paper, or with every agent on paper', () => {
    for (const c of [null, cfg({ accountMode: 'paper' }), cfg({ mcpTradeMode: 'paper' }), cfg({ mcpAgents: [defaultAgent('paper')] })]) {
      show(c);
      expect(bar()).toBeNull();
    }
  });

  it('Back to paper writes the trade mode and nothing else', async () => {
    const update = vi.fn(async (_p: Partial<TraderConfig>) => {});
    show(cfg(), vi.fn(() => update(backToPaperPatch())));
    fireEvent.click(button());
    fireEvent.click(button());                                  // a double click is one save
    await settle();
    expect(update.mock.calls).toEqual([[{ mcpTradeMode: 'paper' }]]);
    expect(toast.error).not.toHaveBeenCalled();
    expect(button().disabled).toBe(false);
  });

  it('a failed save says it is still LIVE, keeps the bar, and can be tried again', async () => {
    const back = show(cfg(), vi.fn(async () => { throw new Error('disk full'); }));
    fireEvent.click(button());
    await settle();
    expect(toast.push).toHaveBeenCalledWith('Agents may still be LIVE. disk full', 'error', 15_000);
    expect(bar()).toBeTruthy();
    fireEvent.click(button());
    await settle();
    expect(back).toHaveBeenCalledTimes(2);
  });
});
