/**
 * One-click connect: main writes our server entry into an AI app's own config file.
 *
 * Copying a config and hand-merging it into a hidden JSON or TOML file is where
 * most people gave up. The rules, in order of how much they matter:
 *
 *  - Never destroy what is there. A dated copy is made before every write, only
 *    our own entry is touched (comments and layout stay as they were), and the
 *    result is read back before it is saved. A file that cannot be read, or has a
 *    mistake in it, is REFUSED with a plain message.
 *  - The token never reaches the renderer. Main asks the backend for the entry,
 *    writes it here, and answers with words.
 *  - Connecting again replaces our entry, it never adds a second one.
 *
 * No `electron` imports (paths come in as arguments), so all of it is tested
 * against temp folders.
 */
import {
  copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, renameSync, statSync, writeFileSync,
} from 'node:fs';
import { dirname, join } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { applyEdits, modify, parse as parseJsonc, type ParseError } from 'jsonc-parser';
import { parse as parseToml } from 'smol-toml';
import { aiAppName, type AiAppId } from '../../shared/aiApps';

export interface PathEnv {
  platform: NodeJS.Platform;
  home: string;
  appData?: string;       // %APPDATA% (Windows)
  localAppData?: string;  // %LOCALAPPDATA% (Windows)
  codexHome?: string;     // $CODEX_HOME, if the user set one
  xdgConfigHome?: string; // $XDG_CONFIG_HOME
  copilotHome?: string;   // $COPILOT_HOME
  claudeConfigDir?: string; // $CLAUDE_CONFIG_DIR (Claude Code's ~/.claude.json moves with it)
}

const isThere = (p: string): boolean => { try { return existsSync(p); } catch { return false; } };

// ── Where each app keeps its servers ────────────────────────────────────────

/** %APPDATA%, ~/Library/Application Support, ~/.config. */
function appSupport(env: PathEnv, ...parts: string[]): string {
  if (env.platform === 'win32') return join(env.appData ?? join(env.home, 'AppData', 'Roaming'), ...parts);
  if (env.platform === 'darwin') return join(env.home, 'Library', 'Application Support', ...parts);
  return dotConfig(env, ...parts);
}

/** ~/.config, which many apps use on Windows and macOS too. */
const dotConfig = (env: PathEnv, ...parts: string[]): string =>
  join(env.xdgConfigHome?.trim() || join(env.home, '.config'), ...parts);

/** The .jsonc file only when it is the one there. */
const jsonOrJsonc = (dir: string, name: string): string =>
  !isThere(join(dir, `${name}.json`)) && isThere(join(dir, `${name}.jsonc`))
    ? join(dir, `${name}.jsonc`) : join(dir, `${name}.json`);

/**
 * Every folder Claude Desktop may read its config from, most likely first.
 * Windows has two installs that do not share a file: the normal one reads
 * %APPDATA%\Claude, the Microsoft Store one a copy under %LOCALAPPDATA%\Packages.
 * Writing only the first left Store users with a config that never loaded.
 */
export function claudeDesktopConfigDirs(env: PathEnv): string[] {
  const dirs = [appSupport(env, 'Claude')];
  if (env.platform === 'win32' && env.localAppData) {
    const pkgs = join(env.localAppData, 'Packages');
    try {
      for (const name of readdirSync(pkgs)) {
        if (/^Claude_/i.test(name)) dirs.push(join(pkgs, name, 'LocalCache', 'Roaming', 'Claude'));
      }
    } catch { /* no Packages folder: no Store install */ }
  }
  return dirs;
}

const codexDir = (env: PathEnv): string => env.codexHome?.trim() || join(env.home, '.codex');

/** The ChatGPT desktop app has its own folder but reads Codex's file. */
function chatgptDirs(env: PathEnv): string[] {
  if (env.platform === 'darwin') return ['/Applications/ChatGPT.app'];
  if (env.platform !== 'win32' || !env.localAppData) return [];
  const pkgs = join(env.localAppData, 'Packages');
  let store: string[] = [];
  try { store = readdirSync(pkgs).filter((n) => /^OpenAI\.ChatGPT/i.test(n)).map((n) => join(pkgs, n)); } catch { /* none */ }
  return [join(env.localAppData, 'Programs', 'ChatGPT'), ...store];
}

interface AppDef {
  /** The keys down to its list of servers. A wrong one is not an error in any
   *  app: the entry is just never loaded. Codex's file is TOML. */
  keys: readonly string[] | 'toml';
  /** Every file that has to get the entry. */
  files: (env: PathEnv) => string[];
  /** Folders or files that exist once the app is installed and has run. */
  signs: (env: PathEnv) => string[];
  /** Where it kept them before. Many apps still import the old file, so an entry
   *  of ours left there would be a second one, with a token that goes stale. */
  before?: { file: (env: PathEnv) => string; keys: readonly string[] };
}

const homeApp = (keys: readonly string[], file: string[], sign: string[] = file.slice(0, -1)): AppDef => ({
  keys, files: (e) => [join(e.home, ...file)], signs: (e) => [join(e.home, ...sign)],
});
const SERVERS = ['mcpServers'] as const;

const claudeCodeFile = (e: PathEnv): string => join(e.claudeConfigDir?.trim() || e.home, '.claude.json');

const APPS: Record<AiAppId, AppDef> = {
  // Kip Agent's engine is Claude Code's and loads the servers in Claude Code's
  // settings (shared/aiApps.ts, ENGINE_OF), so the entry goes in that file. Only
  // its OWN folders say it is installed: Claude Code's would make every Claude
  // Code user a Kip Agent user. 1.0.1 keeps its data in "Krypt Agent".
  'krypt-agent': {
    keys: SERVERS,
    files: (e) => [claudeCodeFile(e)],
    signs: (e) => [
      appSupport(e, 'Krypt Agent'), appSupport(e, 'Kip Agent'),
      ...(e.platform === 'win32' && e.localAppData ? [join(e.localAppData, 'Programs', 'krypt-agent')] : []),
      ...(e.platform === 'darwin' ? ['/Applications/Kip Agent.app'] : []),
    ],
  },
  'claude-code': {
    keys: SERVERS,
    files: (e) => [claudeCodeFile(e)],
    signs: (e) => [join(e.home, '.claude'), claudeCodeFile(e)],
  },
  'claude-desktop': {
    keys: SERVERS,
    // Claude makes its folder when it first runs, so an existing one is an install.
    files: (e) => claudeDesktopConfigDirs(e).filter(isThere).map((d) => join(d, 'claude_desktop_config.json')),
    signs: claudeDesktopConfigDirs,
  },
  codex: {
    keys: 'toml',
    files: (e) => [join(codexDir(e), 'config.toml')],
    signs: (e) => [codexDir(e), ...chatgptDirs(e)],
  },
  cursor: homeApp(SERVERS, ['.cursor', 'mcp.json']),
  // Copilot's own file. VS Code's mcp.json only reaches Copilot through a
  // forwarding step that Microsoft calls temporary.
  vscode: {
    keys: SERVERS,
    files: (e) => [join(e.copilotHome?.trim() || join(e.home, '.copilot'), 'mcp-config.json')],
    signs: (e) => [appSupport(e, 'Code', 'User'), e.copilotHome?.trim() || join(e.home, '.copilot')],
    before: { file: (e) => appSupport(e, 'Code', 'User', 'mcp.json'), keys: ['servers'] },
  },
  // Windsurf became Devin Desktop in June 2026.
  windsurf: {
    keys: SERVERS,
    files: (e) => [e.platform === 'win32' ? appSupport(e, 'devin', 'mcp_config.json') : dotConfig(e, 'devin', 'mcp_config.json')],
    signs: (e) => [appSupport(e, 'devin'), appSupport(e, 'Devin'), dotConfig(e, 'devin'), join(e.home, '.codeium', 'windsurf')],
    before: { file: (e) => join(e.home, '.codeium', 'windsurf', 'mcp_config.json'), keys: SERVERS },
  },
  // Antigravity keeps its folder inside ~/.gemini, so the folder alone proves nothing.
  'gemini-cli': homeApp(SERVERS, ['.gemini', 'settings.json'], ['.gemini', 'settings.json']),
  antigravity: {
    keys: SERVERS,
    files: (e) => [join(e.home, '.gemini', 'config', 'mcp_config.json')],
    signs: (e) => ['config', 'antigravity', 'antigravity-cli'].map((d) => join(e.home, '.gemini', d)),
  },
  opencode: {
    keys: ['mcp'],
    files: (e) => [jsonOrJsonc(dotConfig(e, 'opencode'), 'opencode')],
    signs: (e) => [dotConfig(e, 'opencode'), join(e.home, '.opencode'), join(e.home, '.local', 'share', 'opencode')],
  },
  kilo: {
    keys: ['mcp'],
    files: (e) => [jsonOrJsonc(dotConfig(e, 'kilo'), 'kilo')],
    signs: (e) => [dotConfig(e, 'kilo')],
  },
  cline: homeApp(SERVERS, ['.cline', 'data', 'settings', 'cline_mcp_settings.json'], ['.cline']),
  qwen: homeApp(SERVERS, ['.qwen', 'settings.json']),
  kiro: homeApp(SERVERS, ['.kiro', 'settings', 'mcp.json'], ['.kiro']),
  lmstudio: homeApp(SERVERS, ['.lmstudio', 'mcp.json']),
  junie: homeApp(SERVERS, ['.junie', 'mcp', 'mcp.json'], ['.junie']),
  warp: homeApp(SERVERS, ['.warp', '.mcp.json']),
  droid: homeApp(SERVERS, ['.factory', 'mcp.json']),
  zed: {
    keys: ['context_servers'],
    files: (e) => [e.platform === 'win32' ? appSupport(e, 'Zed', 'settings.json') : dotConfig(e, 'zed', 'settings.json')],
    signs: (e) => [e.platform === 'win32' ? appSupport(e, 'Zed') : dotConfig(e, 'zed')],
  },
  amp: {
    keys: ['amp.mcpServers'],     // one key with a dot in it
    files: (e) => [jsonOrJsonc(dotConfig(e, 'amp'), 'settings')],
    signs: (e) => [dotConfig(e, 'amp')],
  },
  'krypt-code': {
    keys: ['mcp', 'servers'],
    files: (e) => [jsonOrJsonc(dotConfig(e, 'krypt'), 'krypt')],
    signs: (e) => [dotConfig(e, 'krypt'), join(e.home, '.krypt')],
  },
};

/** Is the app on this computer? Looks for its folder and opens nothing. */
export const isFound = (app: AiAppId, env: PathEnv): boolean => APPS[app].signs(env).some(isThere);

/** The folder holding the app's config, if it is there. */
export function configDir(app: AiAppId, env: PathEnv): string | null {
  return APPS[app].files(env).map(dirname).find(isThere) ?? null;
}

// ── Editing one file's text ─────────────────────────────────────────────────

export type EditResult = { ok: true; text: string } | { ok: false; message: string };

const isObject = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v);
const at = (doc: unknown, keys: readonly string[]): unknown =>
  keys.reduce<unknown>((v, k) => (isObject(v) ? v[k] : undefined), doc);
const mistake = (name: string): EditResult => ({
  ok: false,
  message: `The settings file of ${name} has a mistake in it, so nothing was changed. Fix the file, or copy the config and add it yourself.`,
});

/** Set (or with `undefined` remove) servers by name, leaving the rest of the
 *  text, comments included, as it was. */
export function editJson(
  existing: string | null, keys: readonly string[], servers: Record<string, unknown>, name: string,
): EditResult {
  const raw = (existing ?? '').replace(/^\uFEFF/, '');
  const read = (text: string): unknown => {
    if (!text.trim()) return {};
    const errors: ParseError[] = [];
    const doc: unknown = parseJsonc(text, errors, { allowTrailingComma: true });
    return errors.length ? undefined : doc;
  };
  const before = read(raw);
  if (!isObject(before)) return mistake(name);
  for (let i = 1; i <= keys.length; i++) {
    const v = at(before, keys.slice(0, i));
    if (v !== undefined && !isObject(v)) return mistake(name);
  }
  const eol = raw.includes('\r\n') ? '\r\n' : '\n';
  const formattingOptions = { eol, tabSize: 2, insertSpaces: !/^\t/m.test(raw) };
  let text = raw.trim() ? raw : `{}${eol}`;
  const want = structuredClone((at(before, keys) as Record<string, unknown> | undefined) ?? {});
  for (const [server, entry] of Object.entries(servers)) {
    if (entry === undefined && !(server in want)) continue;
    text = applyEdits(text, modify(text, [...keys, server], entry, { formattingOptions }));
    if (entry === undefined) delete want[server]; else want[server] = entry;
  }
  // Read it back: ours is in, and nothing else moved (a file that names the same
  // key twice would fail here instead of losing something).
  const after = read(text);
  const rest = (doc: unknown): unknown => {
    const d = structuredClone(doc) as Record<string, unknown>;
    const parent = at(d, keys.slice(0, -1));
    if (isObject(parent)) delete parent[keys[keys.length - 1]];
    return keys.length > 1 && isObject(parent) && !Object.keys(parent).length
      ? { ...d, [keys[0]]: undefined } : d;
  };
  if (!isObject(after) || !isDeepStrictEqual(at(after, keys) ?? {}, want)
    || JSON.stringify(rest(after)) !== JSON.stringify(rest(before))) return mistake(name);
  return { ok: true, text };
}

/** True for a TOML header line that opens `server`'s table or a table inside it. */
function opens(line: string, server: string): boolean {
  const m = /^\s*\[\s*mcp_servers\.("?)([A-Za-z0-9_-]+)\1(\.[^\]]*)?\s*\]\s*(#.*)?$/.exec(line);
  return !!m && m[2] === server;
}

/**
 * Put `block` (one `[mcp_servers.<name>]` table) into a TOML file's text, and take
 * out the tables of the servers in `remove`. A second table of the same name is a
 * parse error that takes the whole file down, so ours is replaced where it stood.
 * Written another way (a dotted key, an inline table) it is refused.
 */
export function editToml(existing: string | null, remove: string[], block: string | null, name: string): EditResult {
  const raw = (existing ?? '').replace(/^\uFEFF/, '');
  const read = (text: string): Record<string, unknown> | null => { try { return parseToml(text); } catch { return null; } };
  const before = read(raw);
  if (!before) return mistake(name);
  const nl = raw.includes('\r\n') ? '\r\n' : '\n';
  const kept: string[] = [];
  let inOwn = false;
  let where = -1;
  for (const line of raw.length ? raw.split(/\r?\n/) : []) {
    if (/^\s*\[/.test(line)) {
      inOwn = remove.some((s) => opens(line, s));
      if (inOwn && where < 0) where = kept.length;
    }
    if (!inOwn) kept.push(line);
  }
  const head = where < 0 ? kept : kept.slice(0, where);
  const tail = where < 0 ? [] : kept.slice(where);
  const trimEnd = (l: string[]): string[] => { while (l.length && !l[l.length - 1].trim()) l.pop(); return l; };
  while (tail.length && !tail[0].trim()) tail.shift();
  trimEnd(tail);
  const ours = block ? block.trim().split(/\r?\n/) : [];
  const parts = [trimEnd(head), ours, tail].filter((p) => p.length);
  const text = parts.length ? parts.map((p) => p.join(nl)).join(nl + nl) + nl : '';

  const after = read(text);
  const want = { ...((before.mcp_servers as Record<string, unknown>) ?? {}) };
  for (const s of remove) delete want[s];
  if (block) Object.assign(want, parseToml(block).mcp_servers);
  if (!after || !isDeepStrictEqual({ ...((after.mcp_servers as object) ?? {}) }, want)
    || !isDeepStrictEqual({ ...after, mcp_servers: null }, { ...before, mcp_servers: null })) return mistake(name);
  return { ok: true, text };
}

// ── Reading and writing ─────────────────────────────────────────────────────

/** `name.2026-10-07T12-30-05.bak` beside the original, never one that exists: a
 *  second change in the same second would replace the user's own file with ours. */
export function backupPath(file: string, now = new Date()): string {
  const base = `${file}.${now.toISOString().replace(/\.\d+Z$/, '').replace(/:/g, '-')}`;
  let p = `${base}.bak`;
  for (let i = 2; isThere(p); i++) p = `${base}-${i}.bak`;
  return p;
}

/**
 * Write `text`, first copying what was there to a dated .bak. Through a temp file
 * and a rename, so a crash cannot leave half a config. A linked file (dotfiles
 * kept elsewhere) stays a link, and a new file is readable by the user only: it
 * holds a token.
 */
export function writeWithBackup(file: string, text: string, now = new Date()): string | null {
  mkdirSync(dirname(file), { recursive: true });
  const real = isThere(file) ? realpathSync(file) : file;
  let backup: string | null = null;
  let mode = 0o600;
  if (isThere(real)) {
    backup = backupPath(file, now);
    copyFileSync(real, backup);
    mode = statSync(real).mode & 0o777;
  }
  const tmp = `${real}.krypt-tmp`;
  writeFileSync(tmp, text, { encoding: 'utf-8', mode });
  renameSync(tmp, real);
  return backup;
}

export interface Outcome { ok: boolean; message: string; files: string[]; backups: string[] }

const refused = (message: string): Outcome => ({ ok: false, message, files: [], backups: [] });

/** Edit every file of one app, or none: all are worked out before the first is
 *  written, so nobody ends up with one install updated and one silently not. */
function editFiles(app: AiAppId, env: PathEnv, gone: string[], edit: (text: string | null) => EditResult, now: Date): Outcome {
  const { files, before } = APPS[app];
  const all: [string, typeof edit][] = files(env).map((f) => [f, edit]);
  if (before && isThere(before.file(env))) {
    all.push([before.file(env), (text) => editJson(
      text, before.keys, Object.fromEntries(gone.map((s) => [s, undefined])), aiAppName(app))]);
  }
  const name = aiAppName(app);
  const out: Outcome = { ok: true, message: '', files: [], backups: [] };
  const plans: { file: string; text: string }[] = [];
  for (const [file, change] of all) {
    let old: string | null;
    try {
      old = readFileSync(file, 'utf-8');
    } catch (e) {
      // Only "not there" means there is nothing to lose. A file another program
      // is holding was once read as empty, and then replaced by ours alone.
      if ((e as NodeJS.ErrnoException).code !== 'ENOENT') {
        return refused(`${name} is using its settings file right now. Quit ${name}, then try again.`);
      }
      old = null;
    }
    const r = change(old);
    if (!r.ok) return refused(r.message);
    if (r.text !== (old ?? '')) plans.push({ file, text: r.text });
  }
  for (const p of plans) {
    try {
      const b = writeWithBackup(p.file, p.text, now);
      out.files.push(p.file);
      if (b) out.backups.push(b);
    } catch {
      return { ...out, ok: false, message: `The settings file of ${name} could not be written. Quit ${name}, then try again.` };
    }
  }
  return out;
}

/** The server's name in an entry the backend built. */
export function serverNameIn(app: AiAppId, entry: string): string | null {
  const { keys } = APPS[app];
  try {
    const list = keys === 'toml' ? parseToml(entry).mcp_servers : at(JSON.parse(entry), keys);
    return isObject(list) ? Object.keys(list)[0] ?? null : null;
  } catch { return null; }
}

/** Write our entry. `old`: the name it had before (the agent was renamed). */
export function connectApp(app: AiAppId, env: PathEnv, entry: string, old: string | null = null, now = new Date()): Outcome {
  const name = aiAppName(app);
  // An app that is not here would just collect a file nobody reads.
  if (!isFound(app, env)) return refused(`${name} is not on this computer. Install it, open it once, then try again.`);
  const server = serverNameIn(app, entry);
  if (!server) return refused(`The entry for ${name} could not be made. Nothing was changed.`);
  const { keys } = APPS[app];
  const gone = old && old !== server ? old : null;
  return editFiles(app, env, gone ? [server, gone] : [server], (text) => (keys === 'toml'
    ? editToml(text, gone ? [server, gone] : [server], entry, name)
    : editJson(text, keys, {
      ...(gone ? { [gone]: undefined } : {}),
      [server]: (at(JSON.parse(entry), keys) as Record<string, unknown>)[server],
    }, name)), now);
}

/** Take our entry out again. Never deletes a file. */
export function disconnectApp(app: AiAppId, env: PathEnv, server: string, now = new Date()): Outcome {
  const { keys } = APPS[app];
  return editFiles(app, env, [server], (text) => (text === null ? { ok: true, text: '' } : keys === 'toml'
    ? editToml(text, [server], null, aiAppName(app))
    : editJson(text, keys, { [server]: undefined }, aiAppName(app))), now);
}
