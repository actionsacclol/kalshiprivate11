import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { TraderConfig } from '@shared/types';
import type { AiProviderCheck } from '@shared/market';
import { AutopilotQuickstart } from '../src/components/AutopilotQuickstart';
import { MISSIONS } from '../src/utils/autopilotQuickstart';

/**
 * The two screens that switch on the one AI the app pays for by itself: get a
 * key, start. What must hold: before Start only the key is written, and it goes
 * to aiSetKey and nowhere else; Start writes once, always paper; and the user
 * is told about the bill, and about live agents, on the screen with the button.
 */

const app = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
vi.mock('../src/state/AppStateProvider', () => ({ useApp: () => app.value }));

const NO_KEYS = { anthropic: false, openai: false, openrouter: false, gemini: false, ollama: false, lmstudio: false };
const GOOGLE = 'AIzaSyFakeFakeFakeFake';
const CLAUDE = 'sk-ant-api03-fakefakefake';

let order: string[];
let krypt: {
  config: { update: ReturnType<typeof vi.fn> };
  app: { openExternal: ReturnType<typeof vi.fn> };
  terminal: Record<string, ReturnType<typeof vi.fn>>;
};
const onDone = vi.fn();
const onBack = vi.fn();

function setup(cfg: Partial<TraderConfig> = {}, keys: Partial<typeof NO_KEYS> = {}): void {
  // What a new settings file holds.
  app.value = {
    config: { aiProvider: 'anthropic', aiModel: 'claude-opus-5', autopilotMission: '', mcpTradeMode: 'paper', ...cfg },
    refresh: { state: vi.fn(async () => {}) },
  };
  krypt.terminal.aiStatus.mockResolvedValue({
    keys: { ...NO_KEYS, ...keys },
    models: {
      anthropic: ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-opus-5', 'claude-sonnet-5'], openai: ['gpt-5.5'], openrouter: ['google/gemini-2.5-flash'],
      gemini: ['gemini-3.8-flash', 'gemini-3.5-flash-lite'], ollama: ['llama3.1:8b'], lmstudio: [],
    },
    prices: { 'claude-opus-5': { inPerMTok: 5, outPerMTok: 25 }, 'claude-sonnet-5': { inPerMTok: 2, outPerMTok: 10 }, 'claude-sonnet-5-6': { inPerMTok: 2, outPerMTok: 10 } },
  });
}

const flush = async (): Promise<void> => { await act(async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); }); };
const open = async (startAt?: 'key') => {
  const utils = render(<AutopilotQuickstart onDone={onDone} onBack={onBack} startAt={startAt} />);
  await flush();
  return utils;
};
const click = async (id: string): Promise<void> => { fireEvent.click(screen.getByTestId(id)); await flush(); };
const paste = (key: string): void => { fireEvent.change(screen.getByTestId('ai-key-input'), { target: { value: key } }); };
const answer = (a: Partial<AiProviderCheck>): void => { krypt.terminal.aiCheckProvider.mockResolvedValue({ ok: true, message: '', ...a }); };
const bright = (box: HTMLElement): string[] => [...box.querySelectorAll('.glass-btn-primary')].map((b) => b.textContent!.trim());

beforeEach(() => {
  order = [];
  onDone.mockReset();
  onBack.mockReset();
  krypt = {
    config: { update: vi.fn(async () => { order.push('update'); return {}; }) },
    app: { openExternal: vi.fn(async () => {}) },
    terminal: {
      aiStatus: vi.fn(),
      aiSetKey: vi.fn(async () => ({ ok: true })),
      aiCheckProvider: vi.fn(async () => ({ ok: true, message: '' })),
      autopilotRunNow: vi.fn(async () => { order.push('run'); return { ok: true, message: '' }; }),
    },
  };
  (window as unknown as { krypt: unknown }).krypt = krypt;
  setup();
});

describe('the Autopilot setup', () => {
  it('Google first: paste, check, Start. One paper write, then the first run', async () => {
    const { container } = await open();
    expect(screen.getByRole('heading', { name: 'Get a free Google key' })).toBeTruthy();
    expect(bright(container)).toEqual(["Open Google's key page"]);
    fireEvent.click(screen.getByText("Open Google's key page"));
    expect(krypt.app.openExternal).toHaveBeenCalledWith('https://aistudio.google.com/app/apikey');

    paste(GOOGLE);
    expect(bright(container)).toEqual(['Save and check']);
    await click('ai-key-save');
    expect(krypt.terminal.aiSetKey).toHaveBeenCalledWith({ provider: 'gemini', key: GOOGLE });
    expect(krypt.terminal.aiCheckProvider).toHaveBeenCalledWith({ provider: 'gemini' });

    expect(screen.getByRole('heading', { name: 'Ready to start' })).toBeTruthy();
    expect(container.textContent).toContain('Up to 3 times a day, Gemini reads a few markets, writes forecasts and may place practice orders.');
    expect(screen.getByTestId('qs-cost').textContent)
      .toBe("Free within Google's limits. If billing is on in your Google account, Google may charge you.");
    expect(bright(container)).toEqual(['Start']);
    expect(screen.queryByTestId('qs-live-warning')).toBeNull();
    // Nothing but the key so far, and the key is not on the page any more.
    expect(krypt.config.update).not.toHaveBeenCalled();
    expect(krypt.terminal.autopilotRunNow).not.toHaveBeenCalled();
    expect(document.body.innerHTML).not.toContain(GOOGLE);

    await click('qs-turn-on');
    expect(order).toEqual(['update', 'run']);
    expect(krypt.config.update.mock.calls[0][0]).toEqual({
      aiProvider: 'gemini', aiModel: '', autopilotMission: MISSIONS[0].prompt, autopilotIntervalMin: 240,
      autopilotMaxRunsPerDay: 3, autopilotDailyTokenBudget: 300_000, autopilotMaxSteps: 12,
      mcpTradeMode: 'paper', autopilotEnabled: true, autopilotAgentId: 'default',
    });
    expect(onDone).toHaveBeenCalledTimes(1);
  });

  it('a key of another provider switches to it, and Claude does not start on its dearest model', async () => {
    await open();
    paste(CLAUDE);
    expect(screen.getByText('This is a Claude key, so we switched to Claude.')).toBeTruthy();
    expect(screen.getByText('You pay per use. Claude Pro does not include a key.')).toBeTruthy();
    await click('ai-key-save');
    expect(krypt.terminal.aiSetKey).toHaveBeenCalledWith({ provider: 'anthropic', key: CLAUDE });
    expect(screen.getByTestId('qs-cost').textContent).toBe('Up to about $0.84 a day, paid to Anthropic.');
    await click('qs-turn-on');
    expect(krypt.config.update.mock.calls[0][0]).toMatchObject({ aiProvider: 'anthropic', aiModel: 'claude-sonnet-5-6' });
  });

  it('a saved key skips the first screen; Back still leads to another AI', async () => {
    setup({}, { gemini: true });
    await open();
    expect(screen.getByRole('heading', { name: 'Ready to start' })).toBeTruthy();
    fireEvent.click(screen.getByText('Back'));
    await click('qs-other-provider');
    await click('provider-openai');
    expect(screen.getByRole('heading', { name: 'Get an OpenAI key' })).toBeTruthy();
    await click('qs-other-provider');
    await click('provider-gemini');
    expect(screen.getByRole('heading', { name: 'Ready to start' })).toBeTruthy();
    fireEvent.click(screen.getByText('Back'));
    fireEvent.click(screen.getByText('Back'));
    expect(onBack).toHaveBeenCalledTimes(1);
    expect(krypt.config.update).not.toHaveBeenCalled();
    expect(krypt.terminal.aiSetKey).not.toHaveBeenCalled();
  });

  it('startAt="key" opens on the key of the AI in Settings', async () => {
    setup({ aiProvider: 'openrouter', autopilotEnabled: true }, { gemini: true });
    await open('key');
    expect(screen.getByRole('heading', { name: 'Get an OpenRouter key' })).toBeTruthy();
  });

  it('a key that fails keeps the box and shows the engine\'s own sentence', async () => {
    answer({ ok: false, message: 'Google did not accept this key.' });
    await open();
    paste(GOOGLE);
    await click('ai-key-save');
    expect(screen.getByTestId('ai-check-result').textContent).toBe('Google did not accept this key.');
    expect((screen.getByTestId('ai-key-input') as HTMLInputElement).value).toBe(GOOGLE);
    // It is stored, but it does not work: not offered as a saved key.
    expect(screen.queryByTestId('qs-use-saved')).toBeNull();
  });

  it('an error never shows the key', async () => {
    krypt.terminal.aiSetKey.mockRejectedValue(new Error(`could not store ${GOOGLE}`));
    await open();
    paste(GOOGLE);
    await click('ai-key-save');
    expect(screen.getByTestId('ai-check-result').textContent).toBe('could not store ...');
    expect(krypt.terminal.aiCheckProvider).not.toHaveBeenCalled();
  });

  it('a good key whose saved model is gone goes on with a model it can use', async () => {
    setup({ aiProvider: 'gemini', aiModel: 'gemini-2.5-flash' });
    answer({ ok: false, message: 'Pick one from the list in Settings.', model: 'gemini-2.5-flash', models: ['gemini-3.8-flash'] });
    await open();
    paste(GOOGLE);
    await click('ai-key-save');
    await click('qs-turn-on');
    expect(krypt.config.update.mock.calls[0][0]).toMatchObject({ aiProvider: 'gemini', aiModel: 'gemini-3.8-flash' });
  });

  it('a local model: loaded too small stays here, big enough goes on, and it is free', async () => {
    const lm = (context: number | null) => answer({
      provider: 'lmstudio', model: '', models: ['small'], modelInfo: [{ id: 'small', tools: true, context, loaded: true }],
    });
    lm(4096);
    await open();
    await click('qs-other-provider');
    await click('provider-lmstudio');
    expect(screen.getByText('Set the context length to 16384 or more, then load the model.')).toBeTruthy();
    await click('ai-check');
    expect(screen.getByTestId('ai-check-result').textContent)
      .toMatch(/^This model was loaded with room for 4.?096 tokens\. Load it again with 16384 or more\.$/);
    lm(16384);
    await click('ai-check');
    expect(screen.getByTestId('qs-cost').textContent).toBe('Free. It runs on this computer.');
    expect(krypt.terminal.aiSetKey).not.toHaveBeenCalled();
  });

  it('a local model that cannot use tools is refused here, not on its first run', async () => {
    answer({ provider: 'ollama', tools: false, message: 'llama2 cannot use tools.' });
    await open();
    await click('qs-other-provider');
    await click('provider-ollama');
    await click('ai-check');
    expect(screen.getByTestId('ai-check-result').textContent).toBe('llama2 cannot use tools.');
    expect(screen.queryByTestId('qs-turn-on')).toBeNull();
  });

  it('with agents LIVE it says so above Start, and Start writes paper', async () => {
    setup({ mcpTradeMode: 'live' }, { gemini: true });
    await open();
    expect(screen.getByTestId('qs-live-warning').textContent)
      .toBe('Agent trading is LIVE now. Starting this puts every agent back on practice money.');
    await click('qs-turn-on');
    expect(krypt.config.update).toHaveBeenCalledTimes(1);
    expect(krypt.config.update.mock.calls[0][0]).toMatchObject({ mcpTradeMode: 'paper' });
  });

  it('a new key for a running Autopilot keeps the user\'s own job and numbers', async () => {
    setup({
      aiProvider: 'gemini', aiModel: 'gemini-3.5-flash-lite', autopilotEnabled: true, autopilotMission: 'Only weather.',
      autopilotIntervalMin: 90, autopilotMaxRunsPerDay: 5, autopilotDailyTokenBudget: 700_000, autopilotMaxSteps: 18,
    });
    await open('key');
    paste(GOOGLE);
    await click('ai-key-save');
    await click('qs-turn-on');
    expect(krypt.config.update.mock.calls[0][0]).toMatchObject({
      aiModel: 'gemini-3.5-flash-lite', autopilotMission: 'Only weather.', autopilotIntervalMin: 90,
      autopilotMaxRunsPerDay: 5, autopilotDailyTokenBudget: 700_000, autopilotMaxSteps: 18,
    });
  });

  it('Change: job, amount and model reach the write', async () => {
    setup({}, { gemini: true });
    await open();
    fireEvent.change(screen.getByTestId('qs-job'), { target: { value: 'research' } });
    fireEvent.change(screen.getByTestId('qs-budget'), { target: { value: 'standard' } });
    fireEvent.change(screen.getByTestId('qs-model'), { target: { value: 'gemini-3.5-flash-lite' } });
    expect(screen.queryByTestId('qs-agent')).toBeNull(); // one agent: nothing to choose
    await click('qs-turn-on');
    expect(krypt.config.update.mock.calls[0][0]).toMatchObject({
      autopilotMission: MISSIONS[3].prompt, autopilotMaxRunsPerDay: 6, aiModel: 'gemini-3.5-flash-lite',
    });
  });

  it('a save that fails says so and starts nothing', async () => {
    setup({}, { gemini: true });
    krypt.config.update.mockRejectedValue(new Error('disk full'));
    await open();
    await click('qs-turn-on');
    expect(screen.getByTestId('ai-check-result').textContent).toBe('disk full');
    expect(krypt.terminal.autopilotRunNow).not.toHaveBeenCalled();
    expect(onDone).not.toHaveBeenCalled();
  });

  it('a run already going does not get in the way', async () => {
    setup({}, { gemini: true });
    krypt.terminal.autopilotRunNow.mockRejectedValue(new Error('A run is already in progress.'));
    await open();
    await click('qs-turn-on');
    expect(onDone).toHaveBeenCalledTimes(1);
  });
});
