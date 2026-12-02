/**
 * One-click "Add to <app>" for every MCP client the AI Agents page lists:
 * Claude Desktop, Claude Code, Cursor, Windsurf, Gemini CLI, VS Code (Copilot)
 * and OpenCode keep their servers in a JSON file; Codex and the ChatGPT
 * desktop app share one TOML file.
 *
 * Copying a config and hand-merging it into a JSON or TOML file the user has
 * never opened is where non-technical users gave up: the Claude Desktop file
 * lives in a hidden folder (and a DIFFERENT hidden folder for the Microsoft
 * Store build), and a second paste of the Codex block is a TOML parse error
 * that takes every other server in that file down with it.
 *
 * So main writes the entry itself. The rules, in order of how much they
 * matter:
 *
 *  - Never destroy what is there. Every write is preceded by a timestamped
 *    copy of the file as it was, every other entry is kept, and a file that
 *    is not valid JSON is REFUSED with a plain message — "fixing" a file we
 *    cannot read would be overwriting the user's other servers.
 *  - The token never touches the renderer. Main asks the backend for the
 *    snippet (the same one Copy config puts on the clipboard), merges it
 *    here, and answers the renderer with words and paths only.
 *  - Re-adding replaces our own entry rather than appending a second one.
 *
 * Deliberately free of `electron` imports (paths and environment come in as
 * arguments) so the whole thing is tested against temp files; nothing in the
 * test suite touches a real Claude Desktop config.
 */
import {
  copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync, renameSync, statSync, writeFileSync,
} from 'node:fs';
import { dirname, join } from 'node:path';

export interface PathEnv {
  platform: NodeJS.Platform;
  home: string;
  appData?: string;       // %APPDATA% (Windows)
  localAppData?: string;  // %LOCALAPPDATA% (Windows)
  codexHome?: string;     // $CODEX_HOME, if the user set one
  xdgConfigHome?: string; // $XDG_CONFIG_HOME (OpenCode honours it on every OS)
  claudeConfigDir?: string; // $CLAUDE_CONFIG_DIR (Claude Code's ~/.claude.json moves with it)
}

export const CLAUDE_DESKTOP_FILE = 'claude_desktop_config.json';

/**
 * Every folder Claude Desktop may read its config from, most likely first.
 *
 * Windows has two installs that do not share a file: the normal installer
 * reads %APPDATA%\Claude, the Microsoft Store (MSIX) build reads a
 * virtualised copy under %LOCALAPPDATA%\Packages\Claude_<publisher-id>\
 * LocalCache\Roaming\Claude. Writing only the first left Store users with a
 * config that "saved" and never loaded.
 */
export function claudeDesktopConfigDirs(env: PathEnv): string[] {
  if (env.platform === 'darwin') {
    return [join(env.home, 'Library', 'Application Support', 'Claude')];
  }
  if (env.platform === 'win32') {
    const dirs: string[] = [];
    if (env.appData) dirs.push(join(env.appData, 'Claude'));
    if (env.localAppData) {
      const pkgs = join(env.localAppData, 'Packages');
      try {
        for (const name of readdirSync(pkgs)) {
          if (/^Claude_/i.test(name)) dirs.push(join(pkgs, name, 'LocalCache', 'Roaming', 'Claude'));
        }
      } catch { /* no Packages folder: no Store install */ }
    }
    return dirs;
  }
  // Linux has no official build; this is where the community ones look.
  return [join(env.home, '.config', 'Claude')];
}

/** The Claude Desktop folders that exist on this machine (Claude creates its
 *  folder on first launch, so an existing one means an install that ran). */
export function existingClaudeDesktopDirs(env: PathEnv): string[] {
  return claudeDesktopConfigDirs(env).filter((d) => {
    try { return statSync(d).isDirectory(); } catch { return false; }
  });
}

export function codexConfigDir(env: PathEnv): string {
  return env.codexHome && env.codexHome.trim() ? env.codexHome : join(env.home, '.codex');
}

export type MergeResult = { ok: true; text: string; replaced: boolean } | { ok: false; message: string };

/** The key each app keeps its servers under. A wrong one is not an error in
 *  any of them — the entry is just never loaded. */
export type ServersKey = 'mcpServers' | 'servers' | 'mcp';

/**
 * Merge one `{ mcpServers: { name: entry } }` snippet into a Claude Desktop
 * config's text. `existing` null or blank = no file yet.
 */
export function mergeClaudeDesktopConfig(existing: string | null, snippetJson: string): MergeResult {
  return mergeJsonServers(existing, snippetJson, 'mcpServers', 'Claude Desktop');
}

/**
 * Merge one `{ <key>: { name: entry } }` snippet into an app's JSON config
 * text, keeping every other entry and setting. A file that does not parse is
 * refused (VS Code and OpenCode allow comments; stripping them would be
 * rewriting the user's file), never "fixed".
 */
export function mergeJsonServers(
  existing: string | null, snippetJson: string, key: ServersKey, app: string,
): MergeResult {
  let snippet: unknown;
  try {
    snippet = JSON.parse(snippetJson);
  } catch {
    return { ok: false, message: `The app could not build the ${app} entry. Nothing was changed.` };
  }
  const servers = (snippet as Record<string, unknown>)?.[key];
  if (!servers || typeof servers !== 'object' || Array.isArray(servers) || !Object.keys(servers).length) {
    return { ok: false, message: `The app could not build the ${app} entry. Nothing was changed.` };
  }

  let doc: Record<string, unknown> = {};
  const raw = (existing ?? '').replace(/^﻿/, '');
  if (raw.trim()) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return {
        ok: false,
        message: `Your ${app} config file is not valid JSON (it may have comments), so the app left it `
          + 'alone rather than risk your other settings. Open the config folder, fix the file, and try '
          + 'again (or use Copy config and paste it in by hand).',
      };
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return {
        ok: false,
        message: `Your ${app} config file is not in the shape ${app} uses, so the app left it alone. `
          + 'Open the config folder to look at it, or use Copy config.',
      };
    }
    doc = parsed as Record<string, unknown>;
  }
  const cur = doc[key];
  if (cur !== undefined && (cur === null || typeof cur !== 'object' || Array.isArray(cur))) {
    return {
      ok: false,
      message: `The "${key}" section of your ${app} config is not a list of servers, so the `
        + 'app left the file alone. Open the config folder to look at it, or use Copy config.',
    };
  }
  const merged: Record<string, unknown> = { ...((cur as Record<string, unknown>) ?? {}) };
  let replaced = false;
  for (const [name, entry] of Object.entries(servers as Record<string, unknown>)) {
    if (name in merged) replaced = true;
    merged[name] = entry;
  }
  const out = { ...doc, [key]: merged };
  const nl = raw.includes('\r\n') ? '\r\n' : '\n';
  return { ok: true, text: JSON.stringify(out, null, 2).replace(/\n/g, nl) + nl, replaced };
}

/** `[mcp_servers.<name>]` — the table name out of the snippet's first header. */
export function codexServerName(block: string): string | null {
  const m = /^\s*\[\s*mcp_servers\.("?)([A-Za-z0-9_-]+)\1\s*\]/m.exec(block);
  return m ? m[2] : null;
}

/** True for a TOML header line that opens `name`'s table or a sub-table of it. */
function isOwnHeader(line: string, name: string): boolean {
  const m = /^\s*\[\s*mcp_servers\.("?)([A-Za-z0-9_-]+)\1(\.[^\]]*)?\s*\]\s*(#.*)?$/.exec(line);
  return !!m && m[2] === name;
}

/**
 * Put one `[mcp_servers.<name>]` block into a Codex config.toml's text,
 * replacing an earlier copy of the same server rather than appending a
 * second (a duplicate table is a parse error that breaks the whole file).
 *
 * This is a line-level edit of our own table only. If the name shows up any
 * other way (a dotted key, an inline table under `[mcp_servers]`) the edit is
 * refused: we cannot remove that safely, and adding beside it would be the
 * very duplicate this exists to prevent.
 */
export function mergeCodexToml(existing: string | null, block: string): MergeResult {
  const name = codexServerName(block);
  if (!name) return { ok: false, message: 'The app could not build the Codex entry. Nothing was changed.' };
  const raw = (existing ?? '').replace(/^﻿/, '');
  const nl = raw.includes('\r\n') ? '\r\n' : '\n';
  const lines = raw.length ? raw.split(/\r?\n/) : [];
  const kept: string[] = [];
  let inOwn = false;
  let replaced = false;
  let insertAt = -1;
  for (const line of lines) {
    if (/^\s*\[/.test(line)) {
      if (isOwnHeader(line, name)) {
        if (!inOwn && insertAt < 0) insertAt = kept.length;
        inOwn = true;
        replaced = true;
        continue;
      }
      inOwn = false;
    }
    if (!inOwn) kept.push(line);
  }
  const rest = kept.join('\n');
  const esc = name.replace(/[-]/g, '\\-');
  if (new RegExp(`mcp_servers\\s*\\.\\s*"?${esc}"?\\s*[.=]|^\\s*"?${esc}"?\\s*=`, 'm').test(rest)) {
    return {
      ok: false,
      message: `Your Codex config already defines "${name}" in a form the app can't safely edit, so it `
        + 'left the file alone. Open the config folder and remove that entry, or use Copy config.',
    };
  }
  const ours = block.replace(/\r\n/g, '\n').replace(/\n+$/, '').split('\n');
  let outLines: string[];
  if (insertAt >= 0) {
    // Back where it was, so the user's ordering survives a re-add.
    const before = kept.slice(0, insertAt);
    const after = kept.slice(insertAt);
    while (after.length && !after[0].trim()) after.shift();
    outLines = [...before, ...ours, ...(after.length ? ['', ...after] : [])];
  } else {
    const base = [...kept];
    while (base.length && !base[base.length - 1].trim()) base.pop();
    outLines = base.length ? [...base, '', ...ours] : ours;
  }
  while (outLines.length && !outLines[outLines.length - 1].trim()) outLines.pop();
  return { ok: true, text: outLines.join(nl) + nl, replaced };
}

/** `name.2026-10-07T12-30-05.bak` beside the original. */
export function backupPath(file: string, now = new Date()): string {
  const stamp = now.toISOString().replace(/\.\d+Z$/, '').replace(/:/g, '-');
  return `${file}.${stamp}.bak`;
}

export type WriteResult = { ok: true; backup: string | null } | { ok: false; message: string };

/**
 * Write `text` to `file`, first copying whatever was there to a timestamped
 * .bak, then writing atomically (temp file + rename) so a crash mid-write
 * cannot leave half a config behind.
 */
export function writeWithBackup(file: string, text: string, now = new Date()): WriteResult {
  try {
    mkdirSync(dirname(file), { recursive: true });
    let backup: string | null = null;
    if (existsSync(file)) {
      backup = backupPath(file, now);
      copyFileSync(file, backup);
    }
    const tmp = `${file}.krypt-tmp`;
    writeFileSync(tmp, text, 'utf-8');
    renameSync(tmp, file);
    return { ok: true, backup };
  } catch (e) {
    const code = (e as NodeJS.ErrnoException)?.code;
    return {
      ok: false,
      message: code === 'EACCES' || code === 'EPERM' || code === 'EBUSY'
        ? `The app wasn't allowed to write ${file}. If that program is open, quit it and try again.`
        : `The app couldn't write ${file}. Nothing else was changed.`,
    };
  }
}

export interface InstallOutcome {
  ok: boolean;
  message: string;
  files: string[];
  backups: string[];
}

function readOrNull(file: string): string | null {
  try { return existsSync(file) ? readFileSync(file, 'utf-8') : null; } catch { return null; }
}

/**
 * Merge the Claude Desktop entry into every Claude config folder that
 * exists. All-or-nothing on the parse: if ANY existing file is unreadable
 * JSON, nothing is written anywhere, so the user is never left with one
 * install updated and one silently not.
 */
export function installClaudeDesktop(env: PathEnv, snippetJson: string, now = new Date()): InstallOutcome {
  const dirs = existingClaudeDesktopDirs(env);
  if (!dirs.length) {
    return {
      ok: false, files: [], backups: [],
      message: 'Claude Desktop doesn\'t seem to be installed on this computer (its settings folder '
        + 'isn\'t there). Install it, open it once, then press Add again.',
    };
  }
  const plans: { file: string; text: string }[] = [];
  for (const d of dirs) {
    const file = join(d, CLAUDE_DESKTOP_FILE);
    const m = mergeClaudeDesktopConfig(readOrNull(file), snippetJson);
    if (!m.ok) return { ok: false, files: [], backups: [], message: m.message };
    plans.push({ file, text: m.text });
  }
  const files: string[] = [];
  const backups: string[] = [];
  for (const p of plans) {
    const w = writeWithBackup(p.file, p.text, now);
    if (!w.ok) {
      return { ok: files.length > 0, files, backups, message: w.message };
    }
    files.push(p.file);
    if (w.backup) backups.push(w.backup);
  }
  return {
    ok: true, files, backups,
    message: 'Added to Claude Desktop. Now fully quit Claude Desktop (right-click its tray icon → Quit) '
      + 'and open it again — it only reads this file when it starts.',
  };
}

export function installCodex(
  env: PathEnv, block: string, now = new Date(), app: 'Codex' | 'ChatGPT' = 'Codex',
): InstallOutcome {
  const file = join(codexConfigDir(env), 'config.toml');
  const m = mergeCodexToml(readOrNull(file), block);
  if (!m.ok) return { ok: false, files: [], backups: [], message: m.message };
  const w = writeWithBackup(file, m.text, now);
  if (!w.ok) return { ok: false, files: [], backups: [], message: w.message };
  return {
    ok: true, files: [file], backups: w.backup ? [w.backup] : [],
    message: app === 'ChatGPT'
      // The ChatGPT desktop app reads Codex's config.toml (they share it).
      ? `${m.replaced ? 'Updated' : 'Added'} in the config ChatGPT shares with Codex. In ChatGPT open `
        + 'Settings → MCP servers, check it lists the server, and press Restart there.'
      : `${m.replaced ? 'Updated' : 'Added'} in Codex's config. Restart Codex so it picks it up.`,
  };
}

// ── The other JSON apps ─────────────────────────────────────────────────────

/** Where apps keep per-user config: %APPDATA%, ~/Library/Application Support, ~/.config. */
function userConfigDir(env: PathEnv, ...parts: string[]): string {
  if (env.platform === 'win32') return join(env.appData ?? join(env.home, 'AppData', 'Roaming'), ...parts);
  if (env.platform === 'darwin') return join(env.home, 'Library', 'Application Support', ...parts);
  return join(env.xdgConfigHome?.trim() || join(env.home, '.config'), ...parts);
}

/** OpenCode reads ~/.config/opencode on EVERY OS (Windows and macOS too). */
function opencodeDir(env: PathEnv): string {
  return join(env.xdgConfigHome?.trim() || join(env.home, '.config'), 'opencode');
}

/** opencode.jsonc only when it is the one there; it nearly always has
 *  comments, so the merge then refuses it and says so. */
function opencodeFile(env: PathEnv): string {
  const d = opencodeDir(env);
  return !existsSync(join(d, 'opencode.json')) && existsSync(join(d, 'opencode.jsonc'))
    ? join(d, 'opencode.jsonc') : join(d, 'opencode.json');
}

export type JsonApp = 'claude-code' | 'cursor' | 'windsurf' | 'gemini-cli' | 'vscode' | 'opencode';

interface JsonAppDef {
  name: string;
  key: ServersKey;
  file: (env: PathEnv) => string;
  /** Folders that exist once the app is installed and has run (any one counts). */
  signs: (env: PathEnv) => string[];
  /** What to do after the write so the app reads it. */
  then: string;
}

export const JSON_APPS: Record<JsonApp, JsonAppDef> = {
  'claude-code': {
    name: 'Claude Code', key: 'mcpServers',
    // `claude mcp add --scope user` writes here; the same entry, merged.
    file: (env) => join(env.claudeConfigDir?.trim() || env.home, '.claude.json'),
    signs: (env) => [join(env.home, '.claude'), join(env.claudeConfigDir?.trim() || env.home, '.claude.json')],
    then: 'Start a new Claude Code session (or run /mcp) so it picks it up.',
  },
  cursor: {
    name: 'Cursor', key: 'mcpServers',
    file: (env) => join(env.home, '.cursor', 'mcp.json'),
    signs: (env) => [join(env.home, '.cursor')],
    then: 'In Cursor open Settings → MCP, check it is switched on, then start a new chat.',
  },
  windsurf: {
    name: 'Windsurf', key: 'mcpServers',
    file: (env) => join(env.home, '.codeium', 'windsurf', 'mcp_config.json'),
    signs: (env) => [join(env.home, '.codeium', 'windsurf')],
    then: 'In Windsurf open the MCP panel and press Refresh.',
  },
  'gemini-cli': {
    name: 'Gemini CLI', key: 'mcpServers',
    file: (env) => join(env.home, '.gemini', 'settings.json'),
    signs: (env) => [join(env.home, '.gemini')],
    then: 'Start a new Gemini CLI session (/mcp lists it).',
  },
  vscode: {
    name: 'VS Code', key: 'servers',
    file: (env) => userConfigDir(env, 'Code', 'User', 'mcp.json'),
    signs: (env) => [userConfigDir(env, 'Code', 'User')],
    then: 'In VS Code open Copilot Chat in Agent mode and switch the server on under Tools.',
  },
  opencode: {
    name: 'OpenCode', key: 'mcp',
    file: opencodeFile,
    signs: (env) => [opencodeDir(env), join(env.home, '.opencode'), join(env.home, '.local', 'share', 'opencode')],
    then: 'Start a new OpenCode session (its MCP list should show it).',
  },
};

const isDir = (p: string): boolean => { try { return existsSync(p); } catch { return false; } };

/** The folder holding the app's config file, when the app looks installed. */
export function jsonAppDir(app: JsonApp, env: PathEnv): string | null {
  const def = JSON_APPS[app];
  if (!def.signs(env).some(isDir)) return null;
  const d = dirname(def.file(env));
  return isDir(d) ? d : null;
}

/** Merge the entry into one of the JSON apps' config, backing the file up first. */
export function installJsonApp(app: JsonApp, env: PathEnv, snippetJson: string, now = new Date()): InstallOutcome {
  const def = JSON_APPS[app];
  // An app that never ran here would just collect a file nobody reads, and
  // the user would be told "added" for an app they don't have.
  if (!def.signs(env).some(isDir)) {
    return {
      ok: false, files: [], backups: [],
      message: `${def.name} doesn't seem to be installed on this computer (its settings folder isn't there). `
        + 'Install it, open it once, then press Add again — or use Copy config.',
    };
  }
  const file = def.file(env);
  const m = mergeJsonServers(readOrNull(file), snippetJson, def.key, def.name);
  if (!m.ok) return { ok: false, files: [], backups: [], message: m.message };
  const w = writeWithBackup(file, m.text, now);
  if (!w.ok) return { ok: false, files: [], backups: [], message: w.message };
  return {
    ok: true, files: [file], backups: w.backup ? [w.backup] : [],
    message: `${m.replaced ? 'Updated' : 'Added'} in ${def.name}'s config. ${def.then}`,
  };
}
