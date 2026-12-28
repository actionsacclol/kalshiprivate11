import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

/**
 * Stop all used to write the config through config:update, which drops the
 * backend's answer: a wedged backend kept trading on the old settings while
 * the toast said "Stopped". It now goes through main's trading:stopAll, and
 * an unconfirmed stop is an error, never a success.
 */

const app = vi.hoisted(() => ({ value: { config: { enableTrading: true, crypto15mEnabled: true } } }));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn(), push: vi.fn() }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => app.value }));
vi.mock('../src/state/ToastProvider', () => ({ useToast: () => toast }));

import { StopAllButton } from '../src/components/TopBar';

function mount(result: { ok: boolean; message?: string }) {
  const stopAll = vi.fn().mockResolvedValue(result);
  const update = vi.fn();
  (window as any).krypt = { trading: { stopAll }, config: { update } };
  render(<StopAllButton />);
  return { stopAll, update };
}

afterEach(() => { vi.clearAllMocks(); delete (window as any).krypt; });

describe('Stop all', () => {
  it('goes through main, not a bare config write', async () => {
    const { stopAll, update } = mount({ ok: true });
    await act(async () => { fireEvent.click(screen.getByText('Stop all')); });
    expect(stopAll).toHaveBeenCalledTimes(1);
    expect(update).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledTimes(1);
  });

  it('an engine that never confirmed it is an error, never "Stopped"', async () => {
    mount({ ok: false, message: 'Saved as stopped, but the backend did not confirm it' });
    await act(async () => { fireEvent.click(screen.getByText('Stop all')); });
    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith(expect.stringMatching(/did not confirm/));
  });
});

describe('Stop all with nothing running', () => {
  it('stays in the bar, disabled, so the bar does not jump and the button can be found', () => {
    const before = app.value;
    app.value = { config: { enableTrading: false, crypto15mEnabled: false } };
    (window as any).krypt = { trading: { stopAll: vi.fn() }, config: { update: vi.fn() } };
    render(<StopAllButton />);
    expect((screen.getByText('Stop all').closest('button') as HTMLButtonElement).disabled).toBe(true);
    app.value = before;
  });
});
