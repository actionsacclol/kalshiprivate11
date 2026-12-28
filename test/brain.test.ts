import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { BRAIN_BODY_MAX, BRAIN_KINDS, BRAIN_TITLE_MAX } from '@shared/brain';
import {
  cleanBrainId, cleanBrainList, cleanBrainNote, filterAgentConfigPatch, isPersonalKey, omitForShare,
} from '../electron/system/sanitize';
import { NAV_SECTIONS } from '../src/components/nav';
import { PAGE_IDS } from '../src/state/lastPage';

/**
 * The Brain (python/brain.py, src/pages/Brain.tsx): the saved memory about
 * making strategies that the user and every connected AI share. What the
 * window may send: a note's kind, title, body and the strategy it is about.
 * Who wrote it and whether it is pinned are never taken from a note it sends.
 */
const page = (p: string): string => readFileSync(join(__dirname, '..', p), 'utf8');

describe('what the window may send about a note', () => {
  it('passes a note on with only its own four fields', () => {
    expect(cleanBrainNote({
      kind: 'failed', title: 'Fading spikes', body: 'lost 2c', scriptId: 'abc123', id: 7,
      who: 'mcp:sam', whoName: 'Sam', pinned: true, byAgent: true,
    })).toEqual({ kind: 'failed', title: 'Fading spikes', body: 'lost 2c', scriptId: 'abc123', id: 7 });
    expect(cleanBrainNote({ kind: 'lesson', title: 'No body' })).toEqual({ kind: 'lesson', title: 'No body', body: '' });
  });

  it('refuses what is not a note', () => {
    for (const bad of [
      null, 'x', [], {}, { kind: 'idea', title: 'x' }, { kind: 'lesson' }, { kind: 'lesson', title: '   ' },
      { kind: 'lesson', title: 7 }, { kind: 'lesson', title: 'x', body: 5 },
      { kind: 'lesson', title: 'x', id: '7' }, { kind: 'lesson', title: 'x', id: -1 }, { kind: 'lesson', title: 'x', id: 1.5 },
    ]) expect(cleanBrainNote(bad)).toBeNull();
  });

  it('bounds what goes to the engine, which cuts to its own limits', () => {
    const out = cleanBrainNote({ kind: 'research', title: 't'.repeat(9999), body: 'b'.repeat(99999) })!;
    expect((out.title as string).length).toBe(BRAIN_TITLE_MAX * 4);
    expect((out.body as string).length).toBe(BRAIN_BODY_MAX * 4);
    // A script id that is not one this app made is dropped, not passed on.
    expect(cleanBrainNote({ kind: 'research', title: 'x', scriptId: '../../etc' })).not.toHaveProperty('scriptId');
  });

  it('an id is a whole positive number and nothing else', () => {
    expect(cleanBrainId(12)).toBe(12);
    for (const bad of [0, -3, 1.5, '12', null, undefined, NaN, Infinity, 2 ** 31, {}]) expect(cleanBrainId(bad)).toBeNull();
  });

  it('a list asks by kind, words and strategy only', () => {
    expect(cleanBrainList(undefined)).toEqual({});
    expect(cleanBrainList({ kind: 'practice', query: '  doge  ', scriptId: 'abc123', limit: 1e9, who: 'you' }))
      .toEqual({ kind: 'practice', query: 'doge', scriptId: 'abc123' });
    expect(cleanBrainList({ kind: 'tests', query: '   ', scriptId: 'a b' })).toEqual({});
    expect((cleanBrainList({ query: 'q'.repeat(999) }).query as string).length).toBe(120);
  });
});

describe('the AIs’ access to the Brain is the user’s switch', () => {
  it('is on in a new install', () => {
    expect(page('electron/system/settings-store.ts')).toMatch(/\n {2}mcpBrain: true,/);
  });

  it('no agent can write it and no shared profile carries it', () => {
    expect(filterAgentConfigPatch({ mcpBrain: false, minEdgePtsWhale: 2 })).toEqual({ minEdgePtsWhale: 2 });
    expect(isPersonalKey('mcpBrain')).toBe(true);
    expect(omitForShare({ mcpBrain: false, minEdgePtsWhale: 7 })).toEqual({ minEdgePtsWhale: 7 });
  });
});

describe('the page', () => {
  it('sits with the strategies, and is a page the app can reopen on', () => {
    const scripts = NAV_SECTIONS.find((s) => s.id === 'scripts')!;
    expect(scripts.pages.map((p) => p.id)).toEqual(['scripts', 'backtest', 'brain']);
    expect(PAGE_IDS).toContain('brain');
    expect(page('src/App.tsx')).toContain("case 'brain': return <BrainPage");
  });

  it('shows the four kinds the engine keeps, by id', () => {
    const src = page('src/pages/Brain.tsx');
    const py = page('python/brain.py');
    for (const k of BRAIN_KINDS) {
      expect(src).toMatch(new RegExp(`\\n {2}${k}: \\{`));
      expect(py).toContain(`"${k}":`);
    }
    expect(py).toContain(`TITLE_MAX = ${BRAIN_TITLE_MAX}`);
    expect(py).toContain(`BODY_MAX = ${BRAIN_BODY_MAX}`);
  });

  it('says what a note cannot do, and never sends who wrote it', () => {
    const src = page('src/pages/Brain.tsx');
    expect(src).toContain('it changes no rule, limit or setting');
    expect(src).toContain('Never put a key or a password here');
    expect(src).not.toMatch(/brain\.save\(\{[^}]*who/);
    // Delete asks first.
    expect(src).toContain('title="Delete this note?"');
  });

  it('the bridge has the four calls and nothing that names an author', () => {
    const pre = page('electron/preload.ts');
    for (const c of ["'brain:list'", "'brain:save'", "'brain:delete'", "'brain:pin'"]) expect(pre).toContain(c);
    const ipc = page('electron/ipc.ts');
    expect(ipc).toContain("pythonBackend.request('brainPin', { id: nid, on: on === true })");
    expect(ipc).toContain("pythonBackend.request('brainSave', clean)");
  });
});
