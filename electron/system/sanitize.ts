/**
 * Input sanitising for the terminal IPC channels.
 *
 * Extracted from ipc.ts so it can be tested: ipc.ts imports `electron`, which
 * cannot load outside a real Electron process, so everything defined in it was
 * unreachable by any test. These are the functions standing between a hostile
 * renderer and a backend that spends money, which makes them the last thing in
 * the codebase that should have been untestable.
 *
 * They are deliberately dumb: no URLs, no paths, no free-form strings that a
 * downstream layer has to interpret. The renderer names an entity, a column,
 * an interval; everything else is clamped or dropped.
 */
import { cleanAgents, DEFAULT_AGENT_ID, isValidAgentId } from '../../shared/agents';
import { BRAIN_BODY_MAX, BRAIN_KINDS, BRAIN_TITLE_MAX } from '../../shared/brain';

/** Kalshi tickers are `[A-Z0-9._-]`. Anything else is not a ticker, and
 *  rejecting it here means no downstream path has to wonder. */
export const TICKER_RE = /^[A-Za-z0-9._-]{1,120}$/;

export function cleanTicker(v: unknown): string {
  const t = String(v ?? '').trim().toUpperCase();
  return TICKER_RE.test(t) ? t : '';
}

export function clampInt(v: unknown, lo: number, hi: number, dflt: number): number {
  // `Number(null)` and `Number('')` are 0, which is finite — so an explicitly
  // null or empty field used to clamp to the MINIMUM rather than fall back to
  // the default. `{ limit: null }` from the renderer meant limit=1, not 60.
  // Absent is absent, whichever way the renderer spells it.
  if (v === null || v === undefined || v === '') return dflt;
  const n = typeof v === 'number' ? v : Number(v);
  if (!Number.isFinite(n)) return dflt;
  return Math.min(hi, Math.max(lo, Math.round(n)));
}

export const DISCOVER_COLUMNS = new Set([
  'trending', 'closing', 'new', 'volume', 'watchlist',
]);

export const CANDLE_INTERVALS = new Set([1, 60, 1440]);

/** Filters carry only numbers and category names — never a URL, never a
 *  free-form query the backend would have to interpret. */
export function cleanFilters(f: unknown): Record<string, unknown> | null {
  if (!f || typeof f !== 'object') return null;
  const src = f as Record<string, unknown>;
  const out: Record<string, unknown> = {};
  const cats = Array.isArray(src.categories)
    ? src.categories.filter((c): c is string => typeof c === 'string').slice(0, 40)
    : [];
  if (cats.length) out.categories = cats;
  for (const [key, lo, hi] of [
    ['minPriceCents', 1, 99], ['maxPriceCents', 1, 99],
    ['minVolume', 0, 1e9], ['maxHoursToClose', 0, 24 * 365],
  ] as const) {
    const v = src[key];
    if (v === undefined || v === null || v === '') continue;
    const n = Number(v);
    if (Number.isFinite(n)) out[key] = Math.min(hi, Math.max(lo, n));
  }
  return Object.keys(out).length ? out : null;
}

/** Normalise a trade ticket. Every rail — credentials, size caps, notional
 *  caps, market status, sell-without-a-position — is enforced AGAIN in the
 *  python backend. This shapes the message; that one is the gate.
 *
 *  `expectMode` is the account mode the ticket was priced under. The backend
 *  refuses the order if the app is in the other mode by the time it lands: a
 *  ticket filled in on Paper must never become a real order because someone
 *  pressed Go live (or the tray's switch) in between. Anything but the two
 *  exact words is dropped — absent means "no expectation", the old contract. */
export function cleanTicket(req: unknown): {
  ticker: string;
  side: 'yes' | 'no';
  action: 'buy' | 'sell';
  count: number;
  priceCents: number;
  expectMode?: 'paper' | 'live';
} {
  const r = (req ?? {}) as Record<string, unknown>;
  const out: ReturnType<typeof cleanTicket> = {
    ticker: cleanTicker(r.ticker),
    side: r.side === 'no' ? 'no' : 'yes',
    action: r.action === 'sell' ? 'sell' : 'buy',
    count: clampInt(r.count, 0, 1_000_000, 0),
    priceCents: Number(r.priceCents),
  };
  if (r.expectMode === 'paper' || r.expectMode === 'live') out.expectMode = r.expectMode;
  return out;
}

// ── The bot's own data reads ────────────────────────────────────────────────
//
// These used to forward the renderer's object as-is. The backend builds SQL
// from them with placeholders, so this was never an injection hole, but a
// `limit: 1e9` or a status list of ten thousand strings is a renderer asking
// the backend to do unbounded work. Each read names only what it can mean.

export const BOOK_ENVS = new Set(['paper', 'production', 'demo']);
const POSITION_ENVS = new Set(['paper', 'production', 'demo', 'all']);
const POSITION_STATUSES = new Set([
  'submitted', 'partial', 'filled', 'canceled', 'expired', 'gone', 'error', 'dry_run',
]);
const SIGNAL_SOURCES = new Set(['whale', 'momentum', 'manual', 'external', 'convergence']);

/** A ledger scope ('paper' | 'production' | 'demo'), or null for "every book". */
export function cleanBookEnv(v: unknown): 'paper' | 'production' | 'demo' | null {
  const s = String(v ?? '').trim().toLowerCase();
  return BOOK_ENVS.has(s) ? (s as 'paper' | 'production' | 'demo') : null;
}

export function cleanPositionFilter(raw: unknown): Record<string, unknown> {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const out: Record<string, unknown> = { limit: clampInt(r.limit, 1, 2000, 500) };
  if (Array.isArray(r.status)) {
    const st = r.status.filter((s): s is string => typeof s === 'string' && POSITION_STATUSES.has(s));
    if (st.length) out.status = Array.from(new Set(st));
  }
  if (r.resolved === true || r.resolved === false) out.resolved = r.resolved;
  const src = String(r.signalSource ?? '');
  if (SIGNAL_SOURCES.has(src)) out.signalSource = src;
  // Which book's rows: 'paper' | 'production' | 'demo' | 'all'. Absent = the
  // backend's default, the book in force now. Rows always carry `kalshiEnv`,
  // so the renderer filters too.
  const env = String(r.env ?? '').trim().toLowerCase();
  if (POSITION_ENVS.has(env)) out.env = env;
  return out;
}

export function cleanSignalFilter(raw: unknown): Record<string, unknown> {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const out: Record<string, unknown> = { limit: clampInt(r.limit, 1, 1000, 200) };
  const src = String(r.source ?? '');
  if (src === 'whale' || src === 'momentum') out.source = src;
  for (const [k, lo, hi] of [['minConfidence', 0, 100], ['minEdge', -100, 100]] as const) {
    const v = r[k];
    if (v === undefined || v === null || v === '') continue;
    const n = Number(v);
    if (Number.isFinite(n)) out[k] = Math.min(hi, Math.max(lo, n));
  }
  if (r.resolved === true || r.resolved === false) out.resolved = r.resolved;
  return out;
}

export function cleanBotRunsArgs(env: unknown, limit: unknown): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const e = cleanBookEnv(env);
  if (e) out.env = e;
  if (limit !== undefined && limit !== null && limit !== '') out.limit = clampInt(limit, 1, 1000, 100);
  return out;
}

/** The pnl series window, in hours: a week by default, at most a year. */
export function cleanSinceHours(v: unknown): number {
  return clampInt(v, 1, 24 * 366, 168);
}

// ── Backtests ───────────────────────────────────────────────────────────────
//
// A backtest replays a config the renderer supplies over recorded data. The
// backend copies its live config and lays this patch over it for the replay
// only, but "only a replay" is not a reason to accept any shape at all: the
// patch is held to keys the app's config actually has, primitive values, and
// never the personal / arm-switch keys (a backtest has no business carrying
// the account mode, an agent permission or a webhook, even into a copy).

const BACKTEST_MAX_KEYS = 400;

function cleanConfigValue(v: unknown, depth = 0): unknown {
  if (v === null || typeof v === 'boolean') return v;
  if (typeof v === 'number') return Number.isFinite(v) ? v : undefined;
  if (typeof v === 'string') return v.length <= 200 ? v : undefined;
  if (Array.isArray(v) && depth === 0) {
    const items = v.slice(0, 200).map((x) => cleanConfigValue(x, depth + 1));
    return items.every((x) => x !== undefined) ? items : undefined;
  }
  // One level of plain objects, for rule lists ({field, op, value}).
  if (v && typeof v === 'object' && !Array.isArray(v) && depth === 1) {
    const o: Record<string, unknown> = {};
    for (const [k, x] of Object.entries(v as Record<string, unknown>).slice(0, 20)) {
      if (!/^[A-Za-z0-9_]{1,64}$/.test(k)) return undefined;
      const c = cleanConfigValue(x, depth + 1);
      if (c === undefined || (typeof c === 'object' && c !== null)) return undefined;
      o[k] = c;
    }
    return o;
  }
  return undefined;
}

/** A backtest config patch, held to `knownKeys` (the app's config keys). */
export function cleanBacktestConfig(raw: unknown, knownKeys: ReadonlySet<string>): Record<string, unknown> {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
  const out: Record<string, unknown> = {};
  let n = 0;
  for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
    if (n >= BACKTEST_MAX_KEYS) break;
    if (!knownKeys.has(k) || isPersonalKey(k) || MAIN_EXCLUDE.has(k) || k === 'crypto15mRunners') continue;
    const c = cleanConfigValue(v);
    if (c === undefined) continue;
    out[k] = c;
    n++;
  }
  return out;
}

export function cleanBacktestArgs(raw: unknown, knownKeys: ReadonlySet<string>): {
  sinceDays: number; config?: Record<string, unknown>;
} {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const out: { sinceDays: number; config?: Record<string, unknown> } = {
    sinceDays: clampInt(r.sinceDays, 1, 365, 60),
  };
  if (r.config !== undefined) out.config = cleanBacktestConfig(r.config, knownKeys);
  return out;
}

export function cleanC15HistoryArgs(raw: unknown): { limit: number; includePaper: boolean } {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  return { limit: clampInt(r.limit, 1, 500, 200), includePaper: r.includePaper === true };
}

// ── Strategy scripts ────────────────────────────────────────────────────────
//
// Script code is the one free-form string that legitimately crosses this
// boundary: it is the user's program. It is still bounded (a megabyte of
// "code" is not a script), and every id, flag and number around it is held
// to its shape. Trust is a literal `true` or nothing, like the health check's
// `deep`: trusted mode removes the sandbox, so a truthy string from a buggy
// caller must fall to the safe side.

export const SCRIPT_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
export const SCRIPT_CODE_MAX = 200_000;

export function cleanScriptId(v: unknown): string {
  if (typeof v !== 'string') return '';
  const s = v.trim();
  return SCRIPT_ID_RE.test(s) ? s : '';
}

/** Code as typed, or null if it cannot be a script (too long, not a string). */
export function cleanScriptCode(v: unknown): string | null {
  if (v === undefined || v === null) return '';
  if (typeof v !== 'string') return null;
  return v.length <= SCRIPT_CODE_MAX ? v : null;
}

const clip = (v: unknown, max: number): string | undefined =>
  (typeof v === 'string' ? v.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, '').slice(0, max) : undefined);

export function cleanScriptSave(raw: unknown): Record<string, unknown> | null {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const code = cleanScriptCode(r.code);
  if (code === null) return null;
  const out: Record<string, unknown> = { code };
  // An id that is present but malformed is refused rather than dropped:
  // dropping it would save the edit as a NEW script and leave the old one.
  if (r.id !== undefined && r.id !== null && r.id !== '') {
    const id = cleanScriptId(r.id);
    if (!id) return null;
    out.id = id;
  }
  const name = clip(r.name, 120);
  if (name !== undefined) out.name = name;
  const description = clip(r.description, 500);
  if (description !== undefined) out.description = description;
  const notes = clip(r.notes, 5000);
  if (notes !== undefined) out.notes = notes;
  return out;
}

export function cleanScriptBacktestArgs(raw: unknown, knownKeys: ReadonlySet<string>): Record<string, unknown> | null {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const out: Record<string, unknown> = { sinceDays: clampInt(r.sinceDays, 1, 365, 60) };
  if (r.code !== undefined && r.code !== null && r.code !== '') {
    const code = cleanScriptCode(r.code);
    if (code === null) return null;
    out.code = code;
  } else {
    const id = cleanScriptId(r.id);
    if (!id) return null;
    out.id = id;
  }
  if (r.config !== undefined) out.config = cleanBacktestConfig(r.config, knownKeys);
  // The check on the held-back part of the data. Nothing else is passed on:
  // `by` (whose try it is) is the backend's to say, and a window is always "you".
  if (r.heldBack === true) out.heldBack = true;
  return out;
}

// ── The Brain ───────────────────────────────────────────────────────────────
// Who wrote a note is the backend's to say (a window is always "you"), and a
// pin is its own call: neither is passed on from a note the window sends.

export function cleanBrainId(v: unknown): number | null {
  return typeof v === 'number' && Number.isInteger(v) && v > 0 && v < 2 ** 31 ? v : null;
}

export function cleanBrainList(raw: unknown): Record<string, unknown> {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const out: Record<string, unknown> = {};
  if ((BRAIN_KINDS as readonly unknown[]).includes(r.kind)) out.kind = r.kind;
  if (typeof r.query === 'string' && r.query.trim()) out.query = r.query.trim().slice(0, 120);
  const sid = r.scriptId ? cleanScriptId(r.scriptId) : '';
  if (sid) out.scriptId = sid;
  return out;
}

export function cleanBrainNote(raw: unknown): Record<string, unknown> | null {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : null;
  if (!r || !(BRAIN_KINDS as readonly unknown[]).includes(r.kind)) return null;
  if (typeof r.title !== 'string' || !r.title.trim()) return null;
  if (r.body !== undefined && typeof r.body !== 'string') return null;
  const out: Record<string, unknown> = {
    kind: r.kind,
    title: r.title.slice(0, BRAIN_TITLE_MAX * 4),
    body: (r.body ?? '').slice(0, BRAIN_BODY_MAX * 4),
  };
  if (r.id !== undefined) {
    const id = cleanBrainId(r.id);
    if (id === null) return null;
    out.id = id;
  }
  const sid = r.scriptId ? cleanScriptId(r.scriptId) : '';
  if (sid) out.scriptId = sid;
  return out;
}

// ── Turbine library and the Coin Optimizer ──────────────────────────────────

/** `rerun` re-runs every library backtest — real CPU minutes — so only a
 *  literal true asks for it (the Agent Hub reads the cache, never this). */
export function cleanTurbineLibraryArgs(raw: unknown): { rerun?: true; days?: number } {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const out: { rerun?: true; days?: number } = {};
  if (r.rerun === true) out.rerun = true;
  if (r.days !== undefined && r.days !== null && r.days !== '') out.days = clampInt(r.days, 1, 365, 90);
  return out;
}

const OPTIMIZE_GRANULARITY = new Set([1, 2, 3, 4, 6, 8, 12, 24]);

export function cleanOptimizeArgs(raw: unknown): Record<string, unknown> | null {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const coin = String(r.coin ?? '').trim().toUpperCase();
  if (!/^[A-Z]{2,10}$/.test(coin)) return null;
  const g = Number(r.granularityH);
  const out: Record<string, unknown> = {
    coin,
    granularityH: OPTIMIZE_GRANULARITY.has(g) ? g : 4,
    sinceDays: clampInt(r.sinceDays, 1, 365, 30),
    minTrades: clampInt(r.minTrades, 1, 100_000, 12),
    minTradesCoin: clampInt(r.minTradesCoin, 1, 1_000_000, 30),
    holdout: r.holdout === 'off' ? 'off' : 'auto',
  };
  if (Array.isArray(r.strategyNames)) {
    const names = r.strategyNames
      .filter((s): s is string => typeof s === 'string' && s.length > 0 && s.length <= 120)
      .slice(0, 500);
    if (names.length) out.strategyNames = names;
  }
  return out;
}

/** "Open on Kalshi": the renderer names a market; the backend builds the URL
 *  from its own hardcoded host (invariant 3). */
export function cleanMarketUrlArgs(raw: unknown): { ticker: string; eventTicker: string; env: 'paper' | 'production' | 'demo' } | null {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw)) ? raw as Record<string, unknown> : {};
  const ticker = cleanTicker(r.ticker);
  const eventTicker = cleanTicker(r.eventTicker);
  if (!ticker && !eventTicker) return null;
  return { ticker, eventTicker, env: cleanBookEnv(r.env) ?? 'production' };
}

/** The watchlist is main's state; this only normalises one entry. */
export function nextWatchlist(
  current: string[], ticker: string, watched: boolean, cap = 500,
): string[] {
  const t = cleanTicker(ticker);
  if (!t) return current;
  if (watched) {
    return current.includes(t) ? current : [t, ...current].slice(0, cap);
  }
  return current.filter((x) => x !== t);
}

/**
 * The connection health check. The one input is whether to run the NETWORK
 * checks (a signed Kalshi read, the AI provider key check, a loopback call to
 * the HTTP API). Only a literal `true` counts: those checks are meant to run
 * on the user's click, and a truthy string or a stray object from a buggy
 * caller must fall to the free, local-only run — never the other way.
 */
export function cleanHealthArgs(raw: unknown): { deep: boolean } {
  const r = (raw && typeof raw === 'object' && !Array.isArray(raw))
    ? raw as Record<string, unknown> : {};
  return { deep: r.deep === true };
}

// ── The user's named agents ──────────────────────────────────────────────────
//
// The agent list is user state that decides what an AI may trade, so it is
// cleaned at this boundary like a ticket: shared/agents.ts clamps every rule,
// strips control characters from names, keeps Default first, caps the count,
// and only the exact word 'live' is live. The backend validates it again on
// every load (python/mcp_agents.py) — this is main's own check, not a
// substitute for that one.

export const cleanMcpAgents = cleanAgents;

/**
 * A renderer `config:update` patch, with the agent keys made safe. A patch
 * whose `mcpAgents` is not a list is dropped rather than applied: `undefined`
 * survives structured-clone IPC, and spread over the stored config it would
 * have replaced every agent with a bare Default — deleting the user's agents
 * (and, on the next sync, their tokens) because of a renderer bug.
 */
export function cleanConfigPatch<T extends Record<string, unknown>>(patch: T): T {
  if (!patch || typeof patch !== 'object' || Array.isArray(patch)) return {} as T;
  const out: Record<string, unknown> = { ...patch };
  if ('mcpAgents' in out) {
    if (Array.isArray(out.mcpAgents)) out.mcpAgents = cleanAgents(out.mcpAgents);
    else delete out.mcpAgents;
  }
  if ('autopilotAgentId' in out) {
    const id = String(out.autopilotAgentId ?? '').trim().toLowerCase();
    if (isValidAgentId(id)) out.autopilotAgentId = id;
    else delete out.autopilotAgentId;
  }
  return out as T;
}

/** Agent ids in `before` that `after` no longer has: the agents the user
 *  deleted in this save. Drives setConfig's `pruneAgentTokens`. */
export function removedAgentIds(before: unknown, after: unknown): string[] {
  const ids = (l: unknown): string[] => (Array.isArray(l)
    ? l.map((a) => String((a as { id?: unknown })?.id ?? '').trim().toLowerCase()).filter(Boolean) : []);
  const keep = new Set(ids(after));
  return ids(before).filter((id) => !keep.has(id));
}

/** An agent id named by the renderer (Connect, Rotate), or null. Never
 *  defaulted: copying Default's token for a click on another agent would wire
 *  the user's client up as the wrong trader. */
export function cleanAgentIdArg(v: unknown): string | null {
  if (typeof v !== 'string') return null;
  const id = v.trim().toLowerCase();
  return isValidAgentId(id) ? id : null;
}

/**
 * The keys an AI agent's settings patch may NOT carry, whatever the backend
 * let through. The backend classifies every key against the user's MCP
 * permissions; this is main's own second check, because main owns config and
 * an agent that could write the environment, its own permissions or caps, the
 * Autopilot budget, or anything credential-adjacent would have no rails left.
 */
// The account mode (Paper | Live) and the paper bankroll: an agent that could
// flip the first would arm every engine with real money in one write; one
// that could refill the second could make any paper record look like
// anything. kalshiEnv is the retired name of the first.
const AGENT_NEVER_KEYS = new Set(['accountMode', 'paperBankrollUsd', 'paperLiveData', 'kalshiEnv', 'shardAutoMove', 'shardAutoMoveMaxUsdDay']);

export function filterAgentConfigPatch(raw: unknown): Record<string, unknown> {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
  return Object.fromEntries(Object.entries(raw as Record<string, unknown>).filter(([k]) =>
    !AGENT_NEVER_KEYS.has(k)
    && !/^(mcp|remote|ai|autopilot|terminalMax)/.test(k)
    && !/webhook|url|token|discord|telegram|key|secret/i.test(k)));
}

// ── AI providers ────────────────────────────────────────────────────────────
//
// The renderer names a provider by id. Hosts live in python/ai_providers.py
// and never cross this boundary (invariant 3). These are allowlists, not
// defaults: the old `provider === 'openai' ? 'openai' : 'anthropic'` mapped
// every unknown id to Anthropic, which with six providers would have filed a
// Gemini key under the Anthropic name and sent it to the wrong company.

export const AI_PROVIDERS = [
  'anthropic', 'openai', 'openrouter', 'gemini', 'ollama', 'lmstudio',
] as const;
export type AiProviderId = typeof AI_PROVIDERS[number];

/** Providers that take an API key. Ollama and LM Studio run on this machine
 *  and have nothing to store. */
export const AI_KEYED_PROVIDERS: readonly AiProviderId[] = [
  'anthropic', 'openai', 'openrouter', 'gemini',
];

export function cleanAiProvider(v: unknown): AiProviderId | null {
  const p = String(v ?? '').trim().toLowerCase();
  return (AI_PROVIDERS as readonly string[]).includes(p) ? (p as AiProviderId) : null;
}

export function cleanAiKeyProvider(v: unknown): AiProviderId | null {
  const p = cleanAiProvider(v);
  return p && AI_KEYED_PROVIDERS.includes(p) ? p : null;
}

/**
 * An API key as pasted, or null if it cannot be one.
 *
 * `''` is a real answer — it means "remove the saved key" — so an INVALID key
 * must not collapse to it: a paste with a stray control character would
 * otherwise silently delete the key the user already had. Keys go into an
 * HTTP header, so anything outside printable ASCII is refused rather than
 * stripped (a newline in a header value is a header injection, and a key with
 * a character quietly removed is a different, wrong key).
 */
export function cleanApiKey(v: unknown): string | null {
  if (v === null || v === undefined) return '';
  const k = String(v).trim();
  if (k === '') return '';
  if (k.length > 400) return null;
  return /^[\x21-\x7e]+$/.test(k) ? k : null;
}

// ── Profiles never carry personal or arm-switch settings ─────────────────────
// A profile is a strategy snapshot, and profiles are exported and shared. Before
// this rule a profile carried every main-engine key, so applying someone's
// "great settings" file could set mcpTradeMode 'live', mcpLiveApproval false,
// mcpHttpEnabled, remoteTradingEnabled or scriptsLiveEnabled, or raise the
// manual-order caps; and an exported file leaked the user's Discord user id and
// Telegram chat id. Agents, remote control, the AI provider, live arm switches,
// the perps farmer (it places real orders) and the terminal caps are the user's
// own setup: never applied from, imported with, or exported in a profile (a
// local save still snapshots them; applying filters them out).
const PERSONAL_PREFIXES = ['mcp', 'autopilot', 'remote', 'perps'];
const PERSONAL_KEYS = new Set([
  // Paper | Live, and the paper book's bankroll. Applying someone's profile
  // must never switch the app to real money, nor reset what paper means,
  // nor decide that this computer's Kalshi key is used for anything.
  'accountMode', 'paperBankrollUsd', 'paperLiveData',
  // How freely money moves between this account's own exchange shards.
  'shardAutoMove', 'shardAutoMoveMaxUsdDay',
  'aiProvider', 'aiModel', 'aiWebSearch',
  'scriptsLiveEnabled', 'scriptsPaperMode',
  'terminalMaxContracts', 'terminalMaxNotionalUsd',
  'enableDiscord',
]);

/** A Discord webhook URL is a credential: whoever holds it can post into the
 *  user's channel (fake bot signals, say), and diagnostics and logscrub both
 *  treat it as a secret. Matched by name, not by a fixed list, so a webhook
 *  key added later is covered without anyone remembering this file. */
export function isWebhookKey(k: string): boolean {
  return /webhook/i.test(k);
}

export function isPersonalKey(k: string): boolean {
  return PERSONAL_KEYS.has(k) || PERSONAL_PREFIXES.some((p) => k.startsWith(p)) || isWebhookKey(k);
}

/** A copy of `config` without any personal/arm-switch key. */
export function omitPersonal<T extends object>(config: T): Partial<T> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(config as Record<string, unknown>)) {
    if (!isPersonalKey(k)) out[k] = v;
  }
  return out as Partial<T>;
}

// The arm switches (and kalshiEnv, the retired environment switch an old
// file may still carry). Applying a profile never touches these (ipc.ts
// MAIN_EXCLUDE / CRYPTO_ARM_EXCLUDE); a shared file shouldn't carry them
// either, so nobody reads "live" in a file and wonders.
const SHARE_EXCLUDE = new Set([
  'kalshiEnv', 'enableTrading', 'crypto15mEnabled', 'crypto15mLive', 'crypto15mRunners',
]);

/**
 * What a profile file may carry across machines: the strategy and nothing of
 * the user's own. Used on EXPORT (the file gets shared) and on IMPORT (the
 * file came from someone else). The export used to run omitPersonal alone,
 * which let all four Discord webhook URLs ride along in a file the Profiles
 * page calls safe to share.
 */
export function omitForShare<T extends object>(config: T): Partial<T> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(config as Record<string, unknown>)) {
    if (!isPersonalKey(k) && !SHARE_EXCLUDE.has(k)) out[k] = v;
  }
  return out as Partial<T>;
}

/** The exported profile file, exactly as written to disk. Built here rather
 *  than inline in ipc.ts so a test can read the very string a user shares. */
export function profileExportJson<P extends { config: object }>(p: P): string {
  return JSON.stringify({ kryptTraderProfile: 1, profile: { ...p, config: omitForShare(p.config) } }, null, 2);
}

// Profiles store a full config snapshot, but applying one only patches the
// slice for its engine — so a main profile never disturbs the 15m crypto
// settings and vice-versa, and neither re-arms the mode / live switches.
// Webhook URLs are excluded too: profiles can be exported/imported and shared,
// so applying one must never silently redirect (or inject) a Discord webhook
// that exfiltrates balance/P&L/positions. Lives here (not ipc.ts) so the
// Settings "Reset" rule below, which is the same rule, can be tested.
export const MAIN_EXCLUDE: ReadonlySet<string> = new Set([
  'accountMode', 'paperBankrollUsd', 'paperLiveData', 'kalshiEnv', 'enableTrading',
  'eventWebhookUrl', 'statsWebhookUrl', 'whaleWebhookUrl', 'momentumWebhookUrl',
]);

export const isCrypto15mKey = (k: string): boolean => k.startsWith('crypto15m');

/** A key the main bot's settings form owns: what a main profile carries and
 *  what Settings → Reset puts back. Not the 15m engine, not the account mode
 *  or the master switch, and nothing personal (agents, Autopilot, the AI
 *  provider, remote pairing, webhooks, the manual-order caps). */
export function isBotSettingKey(k: string): boolean {
  return !isCrypto15mKey(k) && !MAIN_EXCLUDE.has(k) && !isPersonalKey(k);
}

/**
 * The patch Settings → Reset applies: the bot's own settings back to their
 * defaults, and nothing else.
 *
 * Reset used to replace the WHOLE config with the defaults. That deleted the
 * user's named agents (their tokens lived on in the credential store with no
 * agent to belong to), switched Autopilot and the AI provider back to factory,
 * unpaired the phone, blanked the Discord webhooks and reset the manual-order
 * caps — all behind a button on a page about strategy knobs, confirmed by
 * "Reset all trading settings to defaults?".
 */
export function botSettingsResetPatch<T extends object>(defaults: T): Partial<T> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(defaults as Record<string, unknown>)) {
    if (isBotSettingKey(k)) out[k] = Array.isArray(v) ? [...v] : v;
  }
  return out as Partial<T>;
}

/** A config snapshot with every webhook URL blanked: the shape a stored
 *  profile keeps (TraderConfig needs the keys), minus the secret. Applying a
 *  profile never restores webhooks, so a snapshot of them is only one more
 *  copy of a credential sitting in every saved profile. */
export function blankWebhooks<T extends object>(config: T): T {
  const out: Record<string, unknown> = { ...(config as Record<string, unknown>) };
  for (const k of Object.keys(out)) {
    if (isWebhookKey(k) && typeof out[k] === 'string') out[k] = '';
  }
  return out as T;
}
