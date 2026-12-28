import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import type { PageId } from '../src/state/lastPage';

/** A real agent order expires after 10 minutes. The user must hear about it on
 *  any page, once, and never for an order that is not waiting. */
// App.tsx pulls in every page; these are not under test and slow to load.
vi.mock('../src/pages/Visualizer', () => ({ VisualizerPage: () => null }));
vi.mock('../src/pages/AiAgents', () => ({ AiAgentsPage: () => null }));
vi.mock('../src/components/tour/GuideHost', () => ({ GuideHost: () => null }));

let send: (d: unknown) => void = () => {};
const setPage = vi.fn();
const TEXT = 'Your AI wants to place a real order.';

beforeEach(() => {
  setPage.mockReset();
  (window as unknown as { krypt: unknown }).krypt = {
    terminal: { onMcpOrder: (cb: (d: unknown) => void) => { send = cb; return () => {}; } },
  };
});

async function show(page: PageId) {
  const { useReviewToast } = await import('../src/App');
  const { ToastProvider } = await import('../src/state/ToastProvider');
  const Probe = ({ at }: { at: PageId }) => { useReviewToast(at, setPage); return null; };
  const ui = (at: PageId) => <ToastProvider><Probe at={at} /></ToastProvider>;
  const { rerender } = render(ui(page));
  return (at: PageId) => rerender(ui(at));
}

it('shows once per order; Review opens AI Agents and closes the toast', async () => {
  await show('dashboard');
  act(() => { send({ mode: 'live', message: 'x', approvalId: 7 }); send({ mode: 'live', message: 'x', approvalId: 7 }); });
  expect(screen.getAllByText(TEXT)).toHaveLength(1);
  fireEvent.click(screen.getByText('Review'));
  expect(setPage).toHaveBeenCalledTimes(1);
  expect(setPage).toHaveBeenCalledWith('aiAgents');
  expect(screen.queryByText(TEXT)).toBeNull();
  act(() => send({ mode: 'live', message: 'x', approvalId: 7 }));
  expect(screen.queryByText(TEXT)).toBeNull();
  act(() => send({ mode: 'live', message: 'x', approvalId: 8 }));
  expect(screen.getByText(TEXT)).toBeTruthy();
}, 30_000);

it('is silent for paper, and for a waiting order on AI Agents', async () => {
  const go = await show('dashboard');
  act(() => { send({ mode: 'paper', message: 'practice' }); });
  expect(screen.queryByText('practice')).toBeNull();
  expect(screen.queryByText(TEXT)).toBeNull();
  go('aiAgents');
  act(() => send({ mode: 'live', message: 'x', approvalId: 9 }));
  expect(screen.queryByText(TEXT)).toBeNull();
}, 30_000);

it('tells of every real order that was sent, on every page', async () => {
  // The dialog that turns approvals off promises exactly this.
  const go = await show('dashboard');
  act(() => send({ mode: 'live', message: 'Sam bought 5 YES' }));
  expect(screen.getByText('Sam bought 5 YES')).toBeTruthy();
  go('aiAgents');
  act(() => send({ mode: 'action', message: 'Sam switched an engine on' }));
  expect(screen.getByText('Sam switched an engine on')).toBeTruthy();
}, 30_000);
