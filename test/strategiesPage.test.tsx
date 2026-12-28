// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ScriptBacktest, ScriptExample, UserScript } from '@shared/types';
import { EXAMPLE_BLURBS } from '../src/components/scripts/StrategyList';
import { ScriptsPage } from '../src/pages/Scripts';

const app = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn(), push: vi.fn() }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => app.value }));
vi.mock('../src/state/ToastProvider', () => ({ useToast: () => toast }));
vi.mock('../src/components/ScriptEditor', () => ({ ScriptEditor: ({ value }: { value: string }) => <pre>{value}</pre> }));

const ex = (p: Partial<ScriptExample>): ScriptExample => ({
  id: 'late-favorite', group: 'crypto15m', name: 'Late Favorite Follow', description: 'd',
  code: 'def decide(ctx):\n    return None\n', ...p,
});
const EXAMPLES = [
  ex({}),
  ex({ id: 'big-sports', group: 'signals', name: 'Big Sports Trades', code: 'def decide_signal(s):\n    return None\n' }),
  ex({ id: 'night-shift', group: 'app', name: 'Night Shift', code: 'def supervise(app):\n    return None\n' }),
];
const EMPTY = {
  n: 0, wins: 0, winRate: 0, netEvCentsPerContract: 0, totalPnlUsd: 0, maxDrawdownUsd: 0,
  windowsScanned: 0, byAsset: {}, trades: [], caveats: [], scriptError: null, scriptLogs: [],
} as unknown as ScriptBacktest;

let saved: UserScript[];
let api: Record<string, ReturnType<typeof vi.fn>>;

function mount(config: Record<string, unknown>) {
  app.value = { config, backend: { status: 'online' } };
  render(<ScriptsPage />);
}

beforeEach(() => {
  saved = [];
  api = {
    list: vi.fn(async () => ({ scripts: saved })),
    docs: vi.fn(async () => ({ contract: '', fields: [], builtins: [], rails: {}, examples: EXAMPLES })),
    save: vi.fn(async ({ code, name }: { code: string; name?: string }) => {
      const s = { id: `s${saved.length}`, name, description: '', code, enabled: false, trusted: false, stats: null } as unknown as UserScript;
      saved = [...saved, s];
      return { script: s, errors: [], warnings: [] };
    }),
    backtest: vi.fn(async () => EMPTY),
    onStatus: vi.fn(() => () => {}),
    onLog: vi.fn(() => () => {}),
  };
  (window as any).krypt = {
    scripts: api, config: { update: vi.fn() },
    crypto15m: { priceHistory: async () => null },
  };
});
afterEach(cleanup);

const use = async (name: string) => {
  const card = (await screen.findByText(name)).closest('.krypt-flat') as HTMLElement;
  fireEvent.click([...card.querySelectorAll('button')].pop() as HTMLElement);
};

describe('the Strategies page', () => {
  it('turns an example into a script of your own, switched off, and tests it at once', async () => {
    mount({ accountMode: 'paper' });
    await use('Late Favorite Follow');
    await waitFor(() => expect(api.backtest).toHaveBeenCalledWith({ id: 's0', sinceDays: 30 }));
    expect(api.save).toHaveBeenCalledWith({ code: EXAMPLES[0].code, name: 'Late Favorite Follow' });
    // No prices yet: the download is right there, not on another page.
    expect(await screen.findByText('Price history')).toBeTruthy();
    // Used once, it is opened again instead of copied again.
    fireEvent.click(screen.getByText('All strategies'));
    expect(await screen.findByText('Open yours')).toBeTruthy();
  });

  it('does not show an empty crypto result for one that follows big trades', async () => {
    mount({ accountMode: 'paper' });
    await use('Big Sports Trades');
    await waitFor(() => expect(api.backtest).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText('Testing it on past markets…')).toBeNull());
    expect(screen.queryByText('Max drawdown')).toBeNull();
    expect(screen.queryByText('Price history')).toBeNull();
  });

  it('does not run a test for one that never trades', async () => {
    mount({ accountMode: 'paper' });
    await use('Night Shift');
    expect(await screen.findByText(/nothing to test/)).toBeTruthy();
    expect(api.backtest).not.toHaveBeenCalled();
  });

  it('has one switch in Paper and asks before real orders in Live', async () => {
    mount({ accountMode: 'paper' });
    expect(screen.queryByRole('switch', { name: 'Paper mode' })).toBeNull();
    cleanup();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    mount({ accountMode: 'live' });
    expect(screen.getByRole('switch', { name: 'Paper mode' })).toBeTruthy();
    fireEvent.click(screen.getByRole('switch', { name: 'Run my strategies' }));
    expect(confirm.mock.calls[0][0]).toContain('REAL orders');
    expect((window as any).krypt.config.update).not.toHaveBeenCalled();
    confirm.mockRestore();
  });

  it('describes every example the engine has, and no other', () => {
    const py = readFileSync('python/script_examples.py', 'utf8');
    const ids = [...py.matchAll(/_entry\("([\w-]+)"/g)].map((m) => m[1]);
    expect(Object.keys(EXAMPLE_BLURBS).sort()).toEqual(ids.sort());
  });
});
