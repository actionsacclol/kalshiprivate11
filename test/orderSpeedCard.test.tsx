// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { OrderSpeedCard } from '../src/components/OrderSpeedCard';

const measured = { delayMs: 142, roundMs: 95, exact: true, samples: 5, at: 1 };

function mount(live: boolean) {
  const testOrderSpeed = vi.fn(async () => ({ ok: true, message: '5 test orders placed and cancelled.', latency: measured }));
  (window as any).krypt = { trading: { orderSpeed: async () => ({ latency: null }), testOrderSpeed } };
  render(<OrderSpeedCard live={live} />);
  return testOrderSpeed;
}

afterEach(cleanup);

describe('OrderSpeedCard', () => {
  it('shows a dash until something was measured, and cannot test in Paper', () => {
    const send = mount(false);
    expect(screen.getByText('—')).toBeTruthy();
    fireEvent.click(screen.getByText('Test my speed'));
    expect(screen.queryByText('Send test orders')).toBeNull();
    expect(send).not.toHaveBeenCalled();
  });

  it('sends real orders only after the user confirms', async () => {
    const send = mount(true);
    fireEvent.click(screen.getByText('Test my speed'));
    expect(send).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('Cancel'));
    expect(send).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('Test my speed'));
    fireEvent.click(screen.getByText('Send test orders'));
    await waitFor(() => expect(screen.getByText('142 ms')).toBeTruthy());
    expect(send).toHaveBeenCalledTimes(1);
  });
});
