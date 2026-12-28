// The AI apps the user can connect with one click. The backend builds each
// one's entry (mcp_server.client_config), main knows its file
// (electron/system/agent-config.ts), the connect screen shows it.

/** `says`: how the app names itself when it connects. Forks come before what
 *  they were forked from, because they often keep its name inside theirs. */
export const AI_APPS = [
  // Krypt's own harness, and the one the connect screen recommends (below).
  { id: 'krypt-agent', name: 'Kip Agent', says: /\bkip\b|krypt[- ]agent/ },
  { id: 'claude-code', name: 'Claude Code', says: /claude[- ]code/ },
  { id: 'claude-desktop', name: 'Claude Desktop', says: /claude-ai|claude[- ]desktop/ },
  // One file for both, so one row: the ChatGPT desktop app reads Codex's config.
  { id: 'codex', name: 'ChatGPT and Codex', says: /chatgpt|codex/ },
  // Renamed in November 2026; its files did not move.
  { id: 'cursor', name: 'Cursor (Grok Build)', says: /cursor|grok/ },
  { id: 'vscode', name: 'VS Code (Copilot)', says: /visual studio code|vscode|copilot/ },
  { id: 'antigravity', name: 'Google Antigravity', says: /antigravity/ },
  { id: 'qwen', name: 'Qwen Code', says: /qwen/ },
  { id: 'gemini-cli', name: 'Gemini CLI', says: /gemini/ },
  { id: 'kilo', name: 'Kilo Code', says: /kilo/ },
  { id: 'opencode', name: 'OpenCode', says: /opencode/ },
  { id: 'windsurf', name: 'Devin Desktop (Windsurf)', says: /windsurf|codeium|devin/ },
  { id: 'cline', name: 'Cline', says: /cline/ },
  { id: 'lmstudio', name: 'LM Studio', says: /lm[- ]?studio/ },
  { id: 'zed', name: 'Zed', says: /\bzed\b/ },
  { id: 'kiro', name: 'Kiro', says: /kiro/ },
  { id: 'junie', name: 'JetBrains Junie', says: /junie/ },
  { id: 'warp', name: 'Warp', says: /\bwarp\b/ },
  { id: 'droid', name: 'Factory Droid', says: /droid|factory/ },
  { id: 'amp', name: 'Amp', says: /\bamp\b/ },
  { id: 'krypt-code', name: 'Krypt Code', says: /krypt[- ](code|cli)/ },
] as const satisfies readonly { id: string; name: string; says: RegExp }[];

export type AiAppId = typeof AI_APPS[number]['id'];

/** The app the connect screen names first and recommends, and where to get it. */
export const RECOMMENDED_APP: AiAppId = 'krypt-agent';
export const RECOMMENDED_APP_URL = 'https://krypt.cc/kip';

/** An app that runs another app's engine. It reads that app's settings file, so
 *  one entry serves both, and it connects under that app's name, so from here
 *  the two cannot be told apart. Kip Agent (1.0.1, read 2026-12-27) loads the
 *  servers in Claude Code's settings into its threads; it gives its own name
 *  only for a connector added by hand in its Settings. Kip's own conversation
 *  and automation runs leave those servers out unless the user switches them on
 *  or brings the connector in (afterConnect.ts says how). */
export const ENGINE_OF: Partial<Record<AiAppId, AiAppId>> = { 'krypt-agent': 'claude-code' };

/** The other apps that read the same entry as this one. */
export const sameEntry = (id: AiAppId): AiAppId[] => AI_APPS.map((a) => a.id)
  .filter((o) => o !== id && (ENGINE_OF[o] === id || ENGINE_OF[id] === o));

/** What Copy config can make: an app's own entry, or for an app that is not on
 *  the list a plain one, one as a program it starts, or the bare values to type
 *  into its form. */
export type ConfigTarget = AiAppId | 'other' | 'other-stdio' | 'other-form';

export const isAiApp = (v: unknown): v is AiAppId => AI_APPS.some((a) => a.id === v);
export const isConfigTarget = (v: unknown): v is ConfigTarget =>
  v === 'other' || v === 'other-stdio' || v === 'other-form' || isAiApp(v);
export const aiAppName = (id: AiAppId): string => AI_APPS.find((a) => a.id === id)!.name;

/** Which app a connecting client is, from the name it gives itself. */
export function appOfClient(client: string | null | undefined): AiAppId | null {
  const c = (client ?? '').toLowerCase();
  return AI_APPS.find((a) => a.says.test(c))?.id ?? null;
}

/** The app behind a connection. One that gives a name we do not know is the one
 *  app that was just added and is still silent, when there is exactly one. */
export function appBehind(client: string, waiting: AiAppId[]): AiAppId | null {
  const known = appOfClient(client);
  // Autopilot and the HTTP API use the same agents and are no app of the user's.
  if (known || /^(autopilot|http:|unknown$|$)/i.test(client)) return known;
  return waiting.length === 1 ? waiting[0] : null;
}

/** Every app a connection counts for: the one it names and the apps that run
 *  its engine. When we wrote an entry for any of them (`ours`), only those: a
 *  Claude Code session does not make "Claude Code" connected for somebody who
 *  connected Kip Agent alone. */
export function appsBehind(client: string, waiting: AiAppId[], ours: (id: AiAppId) => boolean): AiAppId[] {
  const id = appBehind(client, waiting);
  if (!id) return [];
  const noted = [id, ...AI_APPS.map((a) => a.id).filter((o) => ENGINE_OF[o] === id)].filter(ours);
  return noted.length ? noted : [id];
}

/** One app as the connect screen shows it. The screen never gets a path or a token. */
export interface AiAppState {
  id: AiAppId;
  /** Its settings folder is on this computer. */
  found: boolean;
  /** `none`: we did not write an entry for this agent. `stale`: we did, and the
   *  port, token or name changed since, so the app is turned away. */
  entry: 'none' | 'current' | 'stale';
  addedAt: number | null;
  /** Last connection or call as this agent since the entry was written. */
  seenAt: number | null;
}
