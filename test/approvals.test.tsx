import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { McpOrderRow } from '@shared/market';

/** Real orders waiting for a yes or a no. One press must be one answer. */

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn(), push: vi.fn() }));
const published = vi.hoisted(() => ({ list: [] as unknown[] }));
vi.mock('../src/state/ToastProvider', () => ({ useToast: () => toast }));
vi.mock('../src/state/activity', () => ({ publishActivity: (f: () => unknown) => { published.list.push(f()); } }));

const { Approvals } = await import('../src/components/agents/Approvals');

type Answer = { ok: boolean; message: string };
let decide: ReturnType<typeof vi.fn>;
beforeEach(() => {
  for (const f of Object.values(toast)) f.mockClear();
  published.list = [];
  decide = vi.fn(async (): Promise<Answer> => ({ ok: true, message: 'Done.' }));
  (window as unknown as { krypt: unknown }).krypt = { terminal: { mcpDecide: decide } };
});

const order = (p: Partial<McpOrderRow> = {}): McpOrderRow => ({
  id: 7, at: '2026-12-24T12:00:00Z', env: 'production', mode: 'live', client: 'claude-desktop 1.2',
  agentId: 'sam', agentName: 'Sports Sam', ticker: 'KXNBA-1', side: 'yes', action: 'buy', count: 4,
  priceCents: 41, forecastId: 3, committedUsd: 1.7, ok: false, orderId: null, filled: null,
  avgFillCents: null, message: '', status: 'pending', ...p,
});
const show = (pending: McpOrderRow[], env = 'production') => {
  const onDone = vi.fn();
  render(<Approvals pending={pending} env={env} onDone={onDone} />);
  return onDone;
};
const q = (name: string): HTMLButtonElement => document.querySelector(`[data-qa="${name}"]`)!;
const settle = async (): Promise<void> => { await act(async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); }); };

describe('orders waiting for your OK', () => {
  it('is not there with nothing waiting', () => {
    show([]);
    expect(document.querySelector('[data-qa="approvals"]')).toBeNull();
  });

  it('shows every fact about the order', () => {
    show([order()]);
    expect(screen.getByText('Real orders waiting for your OK (1)')).toBeTruthy();
    expect(screen.getByText(/^Each one expires after 10 minutes\. Price, limits and today's loss are checked again/)).toBeTruthy();
    const row = q('approval-7').textContent!;
    for (const fact of ['#7', 'Live', 'BUY 4 YES KXNBA-1 @ 41¢', '$1.70', 'Sports Sam', 'claude-desktop 1.2']) {
      expect(row).toContain(fact);
    }
    expect(q('approve-7').textContent).toBe('Approve & send (Live)');
    expect(within(q('approval-7')).getByTitle('Real money').textContent).toBe('Live');
  });

  it('an unknown cost is a dash, a deleted agent says so, an unknown mode claims neither', () => {
    show([order({ committedUsd: null, agentName: null, env: '' })]);
    const row = q('approval-7').textContent!;
    expect(row).toContain('—');
    expect(row).not.toContain('$0');
    expect(row).toContain('deleted agent');
    expect(row).toContain('unknown');
    expect(within(q('approval-7')).queryByTitle(/money/)).toBeNull();
  });

  it('an order from the other mode can only be rejected', async () => {
    show([order({ env: 'production' })], 'paper');
    expect(q('approval-7').textContent).toContain('Made in Live, but the app is now in Paper. You can only reject it.');
    expect(q('approve-7').disabled).toBe(true);
    fireEvent.click(q('approve-7'));
    expect(decide).not.toHaveBeenCalled();
    fireEvent.click(q('reject-7'));
    await settle();
    expect(decide.mock.calls).toEqual([[{ id: 7, approve: false }]]);
  });

  it('one press sends one decision, and an answered order cannot be answered again', async () => {
    const onDone = show([order()]);
    fireEvent.click(q('approve-7'));
    fireEvent.click(q('approve-7'));
    fireEvent.click(q('reject-7'));
    await settle();
    // Still on the page until the list is read again.
    fireEvent.click(q('approve-7'));
    await settle();
    expect(decide.mock.calls).toEqual([[{ id: 7, approve: true }]]);
    expect(onDone).toHaveBeenCalledTimes(1);
    expect(toast.success).toHaveBeenCalledWith('Done.');
    expect(published.list).toEqual([{ kind: 'agent', mode: 'live', message: 'Done.', approvalId: 7, decision: 'approved' }]);
  });

  it('while one is sent, another can be rejected but not approved, and the first stays locked', async () => {
    let finish: (a: Answer) => void = () => {};
    decide.mockImplementationOnce(() => new Promise<Answer>((r) => { finish = r; }));
    show([order(), order({ id: 8 })]);
    fireEvent.click(q('approve-7'));
    expect(q('approve-8').disabled).toBe(true);
    fireEvent.click(q('reject-8'));
    await settle();
    // Answering 8 must not unlock 7: it is still on its way.
    expect(q('approve-7').disabled).toBe(true);
    expect(q('reject-7').disabled).toBe(true);
    finish({ ok: true, message: 'Sent.' });
    await settle();
    expect(decide.mock.calls).toEqual([[{ id: 7, approve: true }], [{ id: 8, approve: false }]]);
  });

  it('a refusal is only a message, never a decision', async () => {
    decide.mockResolvedValueOnce({ ok: false, message: 'Agent order #7 expired; nothing was sent.' });
    const onDone = show([order()]);
    fireEvent.click(q('approve-7'));
    await settle();
    expect(toast.warn).toHaveBeenCalledWith('Agent order #7 expired; nothing was sent.');
    expect(toast.success).not.toHaveBeenCalled();
    expect(published.list).toEqual([{
      kind: 'agent', mode: 'action', message: 'Agent order #7 expired; nothing was sent.', approvalId: null, decision: null,
    }]);
    expect(onDone).toHaveBeenCalledTimes(1);
  });

  it('a failed call shows the error, reads the list again and can be tried again', async () => {
    decide.mockRejectedValueOnce(new Error('[backend_down] The engine is not running.'));
    const onDone = show([order()]);
    fireEvent.click(q('reject-7'));
    await settle();
    expect(toast.error).toHaveBeenCalledWith('The engine is not running.');
    expect(published.list).toEqual([]);
    expect(onDone).toHaveBeenCalledTimes(1);
    expect(q('reject-7').disabled).toBe(false);
  });
});
