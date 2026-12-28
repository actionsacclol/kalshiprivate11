import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { parse as parseJsonc } from 'jsonc-parser';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  backupPath, claudeDesktopConfigDirs, configDir, connectApp, disconnectApp, editJson, editToml, isFound, serverNameIn,
  writeWithBackup, type PathEnv,
} from '../electron/system/agent-config';
import { AiConnections, markOf } from '../electron/system/ai-connections';
import { AI_APPS, appOfClient, RECOMMENDED_APP, sameEntry, type AiAppId } from '../shared/aiApps';

/**
 * Connect, repair and remove, against temp folders: nothing in this suite reads
 * or writes a real app's config.
 */

let root = '';
beforeEach(() => { root = mkdtempSync(join(tmpdir(), 'krypt-agentcfg-')); });
afterEach(() => rmSync(root, { recursive: true, force: true }));

const winEnv = (): PathEnv => (
  { platform: 'win32', home: join(root, 'home'), appData: join(root, 'Roaming'), localAppData: join(root, 'Local') });

/** Each app's file and the keys down to its servers. Written out by hand: a
 *  wrong one is not an error in any app, the entry is just never loaded. */
const WHERE: Record<Exclude<AiAppId, 'codex' | 'krypt-agent'>, [(e: PathEnv) => string, string[]]> = {
  'claude-code': [(e) => join(e.home, '.claude.json'), ['mcpServers']],
  'claude-desktop': [(e) => join(e.appData!, 'Claude', 'claude_desktop_config.json'), ['mcpServers']],
  cursor: [(e) => join(e.home, '.cursor', 'mcp.json'), ['mcpServers']],
  vscode: [(e) => join(e.home, '.copilot', 'mcp-config.json'), ['mcpServers']],
  windsurf: [(e) => join(e.appData!, 'devin', 'mcp_config.json'), ['mcpServers']],
  'gemini-cli': [(e) => join(e.home, '.gemini', 'settings.json'), ['mcpServers']],
  antigravity: [(e) => join(e.home, '.gemini', 'config', 'mcp_config.json'), ['mcpServers']],
  qwen: [(e) => join(e.home, '.qwen', 'settings.json'), ['mcpServers']],
  opencode: [(e) => join(e.home, '.config', 'opencode', 'opencode.json'), ['mcp']],
  kilo: [(e) => join(e.home, '.config', 'kilo', 'kilo.json'), ['mcp']],
  cline: [(e) => join(e.home, '.cline', 'data', 'settings', 'cline_mcp_settings.json'), ['mcpServers']],
  kiro: [(e) => join(e.home, '.kiro', 'settings', 'mcp.json'), ['mcpServers']],
  lmstudio: [(e) => join(e.home, '.lmstudio', 'mcp.json'), ['mcpServers']],
  junie: [(e) => join(e.home, '.junie', 'mcp', 'mcp.json'), ['mcpServers']],
  warp: [(e) => join(e.home, '.warp', '.mcp.json'), ['mcpServers']],
  droid: [(e) => join(e.home, '.factory', 'mcp.json'), ['mcpServers']],
  zed: [(e) => join(e.appData!, 'Zed', 'settings.json'), ['context_servers']],
  amp: [(e) => join(e.home, '.config', 'amp', 'settings.json'), ['amp.mcpServers']],
  'krypt-code': [(e) => join(e.home, '.config', 'krypt', 'krypt.json'), ['mcp', 'servers']],
};
const entryFor = (keys: string[], token = 'tok-123', name = 'krypt-trader'): string => JSON.stringify(
  [...keys].reverse().reduce<unknown>((v, k) => ({ [k]: v }), { [name]: { url: 'http://127.0.0.1:47821/mcp', token } }));
const codex = (token = 'tok-123', name = 'krypt-trader'): string =>
  `[mcp_servers.${name}]\nurl = 'http://127.0.0.1:47821/mcp'\nhttp_headers = { Authorization = 'Bearer ${token}' }\n`;
const CURSOR = entryFor(['mcpServers']);
const get = (doc: unknown, keys: string[]): Record<string, unknown> =>
  keys.reduce<unknown>((v, k) => (v as Record<string, unknown>)?.[k], doc) as Record<string, unknown>;
const put = (file: string, text: string): string => { mkdirSync(dirname(file), { recursive: true }); writeFileSync(file, text); return file; };
const read = (file: string): string => readFileSync(file, 'utf-8');

describe('every app', () => {
  it('is connected in its own file under its own key, and nothing else in the file moves', () => {
    for (const [id, [file, keys]] of Object.entries(WHERE) as [AiAppId, [(e: PathEnv) => string, string[]]][]) {
      const env = { ...winEnv(), home: join(root, id), appData: join(root, id, 'Roaming') };
      const f = file(env);
      const other = [...keys].reverse().reduce<unknown>((v, k) => ({ [k]: v }), { other: { url: 'x' } });
      const before = `// mine\n${JSON.stringify({ theme: 'dark', ...(other as object) }, null, 2)}\n`;
      put(f, before);
      expect(isFound(id, env), id).toBe(true);
      expect(configDir(id, env), id).toBe(dirname(f));

      const r = connectApp(id, env, entryFor(keys));
      expect(r, id).toMatchObject({ ok: true, files: [f] });
      expect(read(f), id).toContain('// mine');
      const doc = parseJsonc(read(f));
      expect(doc.theme, id).toBe('dark');
      expect(Object.keys(get(doc, keys)), id).toEqual(['other', 'krypt-trader']);
      expect(read(r.backups[0]), id).toBe(before);

      expect(disconnectApp(id, env, 'krypt-trader').ok, id).toBe(true);
      expect(parseJsonc(read(f)), id).toEqual(parseJsonc(before));
    }
  });

  it('that is not installed is refused, and no file is made for it', () => {
    const env = winEnv();
    for (const { id } of AI_APPS) {
      expect(isFound(id, env), id).toBe(false);
      const r = connectApp(id, env, id === 'codex' ? codex() : entryFor(id === 'krypt-agent' ? ['mcpServers'] : WHERE[id as 'cursor'][1]));
      expect(r.ok, id).toBe(false);
      expect(r.message).toMatch(/is not on this computer/);
    }
    expect(existsSync(env.home)).toBe(false);
  });

  it("Antigravity's folder inside ~/.gemini does not make Gemini CLI installed", () => {
    const env = winEnv();
    mkdirSync(join(env.home, '.gemini', 'antigravity'), { recursive: true });
    expect(isFound('antigravity', env)).toBe(true);
    expect(isFound('gemini-cli', env)).toBe(false);
  });

  it('is recognised by the name it gives itself', () => {
    const says: Record<string, AiAppId | null> = {
      'claude-code 2.1.358': 'claude-code', 'claude-ai 0.1.0': 'claude-desktop', 'codex-mcp-client 1': 'codex',
      'ChatGPT 1.2': 'codex', 'cursor-vscode 1': 'cursor', 'Visual Studio Code 1.107': 'vscode',
      'gemini-cli-mcp-client': 'gemini-cli', 'qwen-code (gemini)': 'qwen', 'antigravity gemini': 'antigravity',
      'grok-build 1': 'cursor', 'devin 2': 'windsurf', 'my-example': null, unknown: null, '': null,
      'krypt-agent 1.0.1': 'krypt-agent', 'Kip Agent': 'krypt-agent', 'krypt-cli 2': 'krypt-code', skipper: null,
    };
    for (const [name, id] of Object.entries(says)) expect(appOfClient(name), name).toBe(id);
  });
});

describe('a JSON file', () => {
  it('is made from nothing, and keeps comments, tabs, a BOM and CRLF', () => {
    const add = (t: string | null) => editJson(t, ['mcpServers'], { k: { a: 1 } }, 'Cursor');
    const fresh = add(null);
    expect(fresh.ok && JSON.parse(fresh.text)).toEqual({ mcpServers: { k: { a: 1 } } });
    const r = add('\uFEFF{\r\n\t"a": 1, // keep\r\n\t"mcpServers": {},\r\n}\r\n');
    expect(r.ok).toBe(true);
    if (!r.ok) return;
    expect(r.text).toContain('"a": 1, // keep\r\n');
    expect(r.text.replace(/\r\n/g, '')).not.toContain('\n');
    expect(parseJsonc(r.text, [], { allowTrailingComma: true })).toEqual({ a: 1, mcpServers: { k: { a: 1 } } });
  });

  it('with a mistake, or another shape than expected, is refused in plain words', () => {
    for (const bad of ['{ "mcpServers": { , }', '[1]', '{"mcpServers": []}', '{"mcpServers": "x"}', 'hello',
      '{"mcpServers": {"mine": {}}, "mcpServers": {}}']) {
      const r = editJson(bad, ['mcpServers'], { k: { a: 1 } }, 'Cursor');
      expect(r.ok, bad).toBe(false);
      if (!r.ok) expect(r.message).toMatch(/settings file of Cursor has a mistake in it, so nothing was changed/);
    }
  });
});

describe('a TOML file', () => {
  const edit = (t: string | null, remove = ['krypt-trader'], block: string | null = codex()) => editToml(t, remove, block, 'Codex');
  const text = (r: ReturnType<typeof edit>): string => { if (!r.ok) throw new Error(r.message); return r.text; };

  it('keeps everything else, and CRLF', () => {
    const before = 'model = "o4"\n\n[mcp_servers.other]\ncommand = "x"\n';
    expect(text(edit(before))).toBe(`${before}\n${codex()}`);
    expect(text(edit('model = "o4"\r\n'))).toContain('\r\n[mcp_servers.krypt-trader]\r\n');
    expect(text(edit(null))).toBe(codex());
  });

  it('replaces our old table and its sub-tables where they stood', () => {
    const out = text(edit([
      'model = "o4"', '', '[mcp_servers.krypt-trader]', "url = 'http://old'", '[mcp_servers.krypt-trader.env]', 'X = "1"', '',
      '[mcp_servers.krypt-trader-sam]', "url = 'keep-me'", '', '[profiles.fast]', 'model = "x"', ''].join('\n')));
    expect(out).toBe(`model = "o4"\n\n${codex()}\n[mcp_servers.krypt-trader-sam]\nurl = 'keep-me'\n\n[profiles.fast]\nmodel = "x"\n`);
    expect(text(edit(out))).toBe(out);
    expect(text(edit(out, ['krypt-trader'], null))).not.toContain('[mcp_servers.krypt-trader]');
  });

  it('that is broken, or holds our entry written another way, is refused', () => {
    for (const bad of ['model = \n', '[mcp_servers]\nkrypt-trader = { url = "x" }\n', 'mcp_servers.krypt-trader.url = "x"\n']) {
      expect(edit(bad).ok, bad).toBe(false);
    }
  });
});

describe('connecting', () => {
  it('again changes nothing and makes no second backup; a renamed agent leaves no old entry', () => {
    const env = winEnv();
    const f = put(join(env.home, '.cursor', 'mcp.json'), '{}');
    expect(connectApp('cursor', env, CURSOR).backups).toHaveLength(1);
    expect(connectApp('cursor', env, CURSOR)).toMatchObject({ ok: true, files: [], backups: [] });
    expect(connectApp('cursor', env, entryFor(['mcpServers'], 't', 'krypt-trader-sam'), 'krypt-trader', new Date(0)).ok).toBe(true);
    expect(Object.keys(JSON.parse(read(f)).mcpServers)).toEqual(['krypt-trader-sam']);
  });

  it('a file that cannot be read is never treated as an empty one', () => {
    const env = winEnv();
    mkdirSync(join(env.home, '.cursor', 'mcp.json'), { recursive: true });   // reading it fails, and not with "not there"
    const r = connectApp('cursor', env, CURSOR);
    expect(r).toMatchObject({ ok: false, files: [] });
    expect(r.message).toMatch(/Quit Cursor \(Grok Build\), then try again/);
  });

  it('Claude Desktop: the normal install and the Microsoft Store one, or neither', () => {
    const env = winEnv();
    const store = join(env.localAppData!, 'Packages', 'Claude_abc', 'LocalCache', 'Roaming', 'Claude');
    const normal = join(env.appData!, 'Claude');
    mkdirSync(join(env.localAppData!, 'Packages', 'Other_1'), { recursive: true });
    mkdirSync(normal, { recursive: true });
    const bad = put(join(store, 'claude_desktop_config.json'), '{ broken');
    expect(claudeDesktopConfigDirs(env)).toEqual([normal, store]);
    expect(connectApp('claude-desktop', env, CURSOR).ok).toBe(false);
    expect(readdirSync(normal)).toEqual([]);
    expect(read(bad)).toBe('{ broken');
    writeFileSync(bad, '{}');
    expect(connectApp('claude-desktop', env, CURSOR).files).toHaveLength(2);
  });

  it('an app that moved its file gets the new one, and our entry leaves the old one', () => {
    const env = winEnv();
    const old = put(join(env.appData!, 'Code', 'User', 'mcp.json'), entryFor(['servers']).replace('{"servers":{', '{"servers":{"mine":{},'));
    const r = connectApp('vscode', env, CURSOR);
    expect(r.files).toEqual([join(env.home, '.copilot', 'mcp-config.json'), old]);
    expect(JSON.parse(read(old))).toEqual({ servers: { mine: {} } });
    // Removing works even when only the old file exists.
    const dev = put(join(env.home, '.codeium', 'windsurf', 'mcp_config.json'), CURSOR);
    expect(disconnectApp('windsurf', env, 'krypt-trader').files).toEqual([dev]);
    expect(existsSync(join(env.appData!, 'devin'))).toBe(false);
  });

  it('honours CODEX_HOME, CLAUDE_CONFIG_DIR and an existing .jsonc file', () => {
    const env: PathEnv = { platform: 'linux', home: join(root, 'h'), codexHome: join(root, 'cx'), claudeConfigDir: join(root, 'cc') };
    put(join(env.codexHome!, 'config.toml'), codex('old'));
    put(join(env.claudeConfigDir!, '.claude.json'), '{"numStartups": 4}');
    const oc = put(join(env.home, '.config', 'opencode', 'opencode.jsonc'), '{ /* mine */ }');
    expect(connectApp('codex', env, codex()).ok).toBe(true);
    expect(read(join(env.codexHome!, 'config.toml'))).toBe(codex());
    expect(connectApp('claude-code', env, CURSOR).files).toEqual([join(env.claudeConfigDir!, '.claude.json')]);
    expect(connectApp('opencode', env, entryFor(['mcp'])).files).toEqual([oc]);
  });

  it('writes a dated backup beside the file, and none for a new file', () => {
    expect(backupPath('/x/c.json', new Date('2026-01-02T03:04:05.000Z'))).toBe('/x/c.json.2026-01-02T03-04-05.bak');
    const f = join(root, 'new', 'c.json');
    expect(writeWithBackup(f, 'mine')).toBeNull();
    // Two changes in one second: the first backup, the user's own file, stays.
    const [a, b] = [1, 2].map((i) => writeWithBackup(f, `ours ${i}`, new Date(0))!);
    expect([read(a), read(b), read(f)]).toEqual(['mine', 'ours 1', 'ours 2']);
  });
});

describe('what the app remembers', () => {
  it('says current, stale or none, never holds the token, and only counts the app and agent it wrote', async () => {
    const file = join(root, 'ai-connections.json');
    const c = new AiConnections(file);
    expect(serverNameIn('cursor', CURSOR)).toBe('krypt-trader');
    expect(serverNameIn('codex', codex())).toBe('krypt-trader');
    c.added('cursor', 'default', 'krypt-trader', CURSOR, 1_000);
    expect(read(file)).not.toContain('tok-123');
    expect(read(file)).toContain(markOf(CURSOR));

    const list = (now: string) => new AiConnections(file).list('default', (id) => id === 'zed', async () => now);
    const by = async (now: string, id: AiAppId) => (await list(now)).find((a) => a.id === id);
    expect(await by(CURSOR, 'cursor')).toEqual({ id: 'cursor', found: false, entry: 'current', addedAt: 1_000, seenAt: null });
    expect((await by(entryFor(['mcpServers'], 'rotated'), 'cursor'))?.entry).toBe('stale');
    expect(await by(CURSOR, 'zed')).toMatchObject({ found: true, entry: 'none' });

    c.seen('cursor-vscode 1.0', 'sam', 2_000);
    c.seen('claude-code 1', 'default', 2_000);
    c.seen({ odd: 1 }, null, 2_000);
    expect(c.get('cursor', 'default')?.seenAt).toBeNull();
    c.seen('cursor-vscode 1.0', 'default', 2_000);
    expect(new AiConnections(file).get('cursor', 'default')?.seenAt).toBe(2_000);
    c.removed('cursor', 'default');
    expect((await by(CURSOR, 'cursor'))?.entry).toBe('none');
  });

  it('an unknown name is the one app still waiting; an app we never noted is handed back', () => {
    const c = new AiConnections(join(root, 'n.json'));
    expect(c.seen('claude-code 2', 'default')).toBe('claude-code');
    c.added('cline', 'default', 'krypt-trader', CURSOR, 1);
    for (const name of ['autopilot (gpt)', 'http:curl', 'unknown']) expect(c.seen(name, 'default', 5)).toBeNull();
    expect(c.get('cline', 'default')?.seenAt).toBeNull();
    c.seen('Some New Name 3', 'default', 5);
    expect(c.get('cline', 'default')?.seenAt).toBe(5);
    c.added('zed', 'default', 'k', CURSOR, 1);
    c.added('amp', 'default', 'k', CURSOR, 1);
    c.seen('Some New Name 3', 'default', 9);
    expect([c.get('zed', 'default')?.seenAt, c.get('amp', 'default')?.seenAt]).toEqual([null, null]);
  });

  it('starts empty from a broken note', () => {
    expect(new AiConnections(put(join(root, 'n.json'), '{oops')).get('cursor', 'default')).toBeNull();
  });
});

describe("Kip Agent, which runs Claude Code's engine", () => {
  it('is the first app on the list and the one recommended', () => {
    expect(AI_APPS[0].id).toBe(RECOMMENDED_APP);
    expect(sameEntry('krypt-agent')).toEqual(['claude-code']);
    expect(sameEntry('claude-code')).toEqual(['krypt-agent']);
    expect(sameEntry('cursor')).toEqual([]);
  });

  it("is installed by its own folder, never by Claude Code's", () => {
    const env = winEnv();
    put(join(env.home, '.claude.json'), '{}');
    mkdirSync(join(env.home, '.claude'), { recursive: true });
    expect(isFound('claude-code', env)).toBe(true);
    expect(isFound('krypt-agent', env)).toBe(false);
    mkdirSync(join(env.appData!, 'Krypt Agent'), { recursive: true });
    expect(isFound('krypt-agent', env)).toBe(true);
  });

  it('gets its entry in the file Claude Code reads, and the two share that one entry', () => {
    const env = winEnv();
    mkdirSync(join(env.localAppData!, 'Programs', 'krypt-agent'), { recursive: true });
    const f = join(env.home, '.claude.json');
    expect(connectApp('krypt-agent', env, entryFor(['mcpServers']))).toMatchObject({ ok: true, files: [f] });
    expect(Object.keys(JSON.parse(read(f)).mcpServers)).toEqual(['krypt-trader']);
    mkdirSync(join(env.home, '.claude'), { recursive: true });
    expect(connectApp('claude-code', env, entryFor(['mcpServers'], 'tok-456')).ok).toBe(true);
    const servers = JSON.parse(read(f)).mcpServers;
    expect(Object.keys(servers)).toEqual(['krypt-trader']);
    expect(servers['krypt-trader'].token).toBe('tok-456');
    expect(disconnectApp('krypt-agent', env, 'krypt-trader').ok).toBe(true);
    expect(JSON.parse(read(f)).mcpServers?.['krypt-trader']).toBeUndefined();
  });

  it('a Claude Code session counts for the one that was connected, and for both when both were', () => {
    const c = new AiConnections(join(root, 'notes.json'));
    c.added('krypt-agent', 'default', 'krypt-trader', CURSOR, 1_000);
    expect(c.seen('claude-code 2.1', 'default', 5_000)).toBeNull();      // no entry is noted for Claude Code
    expect(c.get('krypt-agent', 'default')?.seenAt).toBe(5_000);
    expect(c.get('claude-code', 'default')).toBeNull();
    c.added('claude-code', 'default', 'krypt-trader', CURSOR, 6_000);
    expect(c.seen('claude-code 2.1', 'default', 100_000)).toBeNull();
    expect(c.get('claude-code', 'default')?.seenAt).toBe(100_000);
    expect(c.get('krypt-agent', 'default')?.seenAt).toBe(100_000);
    // Neither was connected here: Claude Code added by hand, as it always was.
    const d = new AiConnections(join(root, 'notes2.json'));
    expect(d.seen('claude-code 2.1', 'default')).toBe('claude-code');
    // A connector added in Kip Agent's own settings gives its own name.
    expect(d.seen('krypt-agent 1.0.1', 'default')).toBe('krypt-agent');
  });
});
