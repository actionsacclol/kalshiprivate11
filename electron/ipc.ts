import { app, BrowserWindow, clipboard, dialog, ipcMain, shell } from 'electron';
import * as os from 'node:os';
import { readFileSync, closeSync, existsSync, openSync, readSync, statSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import type {
  ActionResult,
  AppState,
  BotPosition,
  CredentialDiagnosis,
  CredentialsInput,
  CredentialsState,
  CredentialsTestResult,
  PositionFilter,
  Profile,
  ProfileKind,
  RuleCondition,
  SignalFilter,
  TraderConfig,
} from '../shared/types';
import { setStartWithWindows } from './system/autostart';
import { pythonBackend } from './system/python-backend';
import { getReferralUrl } from './system/referrals';
import * as store from './system/settings-store';
import { migrateConfig } from './system/legacy-settings';
import {
  CANDLE_INTERVALS, cleanAiKeyProvider, cleanAiProvider, cleanApiKey, cleanFilters,
  cleanAgentIdArg, cleanConfigPatch,
  cleanHealthArgs, cleanTicker, cleanTicket, clampInt, DISCOVER_COLUMNS, isPersonalKey,
  nextWatchlist, omitForShare, blankWebhooks, profileExportJson,
  MAIN_EXCLUDE, isCrypto15mKey, cleanPositionFilter, cleanSignalFilter, cleanBotRunsArgs,
  cleanSinceHours, cleanBacktestArgs, cleanC15HistoryArgs, cleanScriptId, cleanScriptCode,
  cleanScriptSave, cleanScriptBacktestArgs, cleanTurbineLibraryArgs, cleanOptimizeArgs,
  cleanBrainId, cleanBrainList, cleanBrainNote,
  cleanMarketUrlArgs, removedAgentIds,
} from './system/sanitize';
import { configDir, connectApp, disconnectApp, isFound, serverNameIn, type PathEnv } from './system/agent-config';
import { AiConnections } from './system/ai-connections';
import { aiAppName, isAiApp, isConfigTarget, sameEntry, type AiAppId } from '../shared/aiApps';
import type { McpSeen } from '../shared/market';
import { stopAllPatch } from '../shared/stopAll';
import { checkKalshiKeys } from '../shared/kalshiKeys';
import { gateStep } from '../shared/kalshiGate';
import { encodeRpcError, UNCONFIRMED } from '../shared/errors';
import { ONBOARDING_REVISION } from '../shared/onboarding';

/** What a stopped backend says, per action. There is no Start button on the
 *  Logs page (an old message sent people looking for one); the top bar's
 *  Restart is the one control that brings the engine back. */
function backendDownText(what: string): string {
  return `The trading engine isn't running, so the app can't ${what} right now. `
    + 'Press Restart in the top bar. If it keeps stopping, Logs → Copy diagnostics shows why.';
}

const NOT_RUNNING = "The trading engine isn't running. Press Restart in the top bar, then try again.";

/** Every key the app's config has, for holding backtest patches to it. */
let configKeySet: Set<string> | null = null;
const configKeys = (): Set<string> => (configKeySet ??= new Set(Object.keys(store.DEFAULT_CONFIG)));


const ok = <T>(data?: T, message?: string): ActionResult<T> => ({
  ok: true,
  data,
  message,
});
const err = (message: string): ActionResult => ({ ok: false, message });

// MAIN_EXCLUDE (what a main profile never carries or applies) lives in
// sanitize.ts, beside the Settings → Reset rule that shares it.
// crypto15mRunners is workspace-level (the whole Multi-Run roster), not part of
// any single strategy snapshot — a runner references a profile's config, so a
// profile must never capture or overwrite the roster.
const CRYPTO_ARM_EXCLUDE = new Set(['crypto15mEnabled', 'crypto15mLive', 'crypto15mRunners']);

// Per-source category lists have no Settings control. The built-in presets
// that used to install them are gone; today only an AI agent with the
// engine-settings toggle can set them (mcp_workbench files them under strategy
// posture), and the trader still honours them. Since no settings form shows
// them, a saved profile must neither carry them invisibly nor leave one
// behind: they are excluded from profile slices and reset when a main profile
// is applied, so the config after an apply is exactly what the profile's form
// shows. While one is in force the Dashboard warning names it.
const HIDDEN_SOURCE_FILTERS = new Set(['allowedWhaleCategories', 'allowedMomentumCategories']);

function profileSlice(config: TraderConfig, kind: ProfileKind): Partial<TraderConfig> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(config)) {
    const crypto = isCrypto15mKey(k);
    if (kind === 'crypto15m') {
      if (crypto && !CRYPTO_ARM_EXCLUDE.has(k)) out[k] = v;
    } else if (!crypto && !MAIN_EXCLUDE.has(k) && !HIDDEN_SOURCE_FILTERS.has(k) && !isPersonalKey(k)) {
      out[k] = v;
    }
  }
  return out as Partial<TraderConfig>;
}

// Imported profile JSON is untrusted: coerce every known key to the type of
// its DEFAULT_CONFIG counterpart and drop what doesn't fit — the backend does
// not re-coerce the main-engine gate keys, so e.g. a string minConfidenceWhale
// ("60") would crash every trade scan cycle with a float<str TypeError.
function sanitizeImportedConfig(raw: unknown): Partial<TraderConfig> {
  const out: Record<string, unknown> = {};
  if (!raw || typeof raw !== 'object') return out as Partial<TraderConfig>;
  const defaults = store.DEFAULT_CONFIG as unknown as Record<string, unknown>;
  const drop = (k: string, why: string): void => {
    appendLog({
      ts: new Date().toISOString(), level: 'WARN', source: 'main',
      msg: `profile import: dropped config key "${k}" (${why})`,
    });
  };
  for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
    if (!(k in defaults)) { drop(k, 'unknown key'); continue; }
    if (k === 'crypto15mRules') {
      if (!Array.isArray(v)) { drop(k, 'expected an array'); continue; }
      out[k] = v
        .filter((r: any) => r && typeof r === 'object'
          && typeof r.field === 'string'
          && ['>=', '<=', '>', '<'].includes(r.op)
          && Number.isFinite(Number(r.value)))
        .map((r: any): RuleCondition => ({ field: r.field, op: r.op, value: Number(r.value) }));
      continue;
    }
    if (k === 'crypto15mHours') {
      // numeric UTC-hour list (not a string list); null = use the window.
      if (v === null) { out[k] = null; continue; }
      if (Array.isArray(v)) {
        out[k] = v.filter((x) => typeof x === 'number' && x >= 0 && x <= 23);
        continue;
      }
      drop(k, 'expected an hour list'); continue;
    }
    const d = defaults[k];
    if (d === null || Array.isArray(d)) {
      // string-list keys; the null-defaulted ones (allowed*Categories,
      // crypto15mAssets) also accept null = "no restriction".
      if (v === null && d === null) { out[k] = null; continue; }
      if (Array.isArray(v)) { out[k] = v.filter((x) => typeof x === 'string'); continue; }
      drop(k, 'expected a string list');
      continue;
    }
    switch (typeof d) {
      case 'number': {
        if (v === null && k === 'orderExpirationSec') { out[k] = null; break; }
        const n = typeof v === 'number' ? v
          : typeof v === 'string' && v.trim() !== '' ? Number(v) : NaN;
        if (Number.isFinite(n)) out[k] = n;
        else drop(k, 'expected a number');
        break;
      }
      case 'boolean':
        if (typeof v === 'boolean') out[k] = v;
        else if (v === 'true' || v === 'false') out[k] = v === 'true';
        else drop(k, 'expected a boolean');
        break;
      case 'string':
        if (typeof v === 'string') out[k] = v;
        else drop(k, 'expected a string');
        break;
      default:
        drop(k, 'unsupported type');
        break;
    }
  }
  return out as Partial<TraderConfig>;
}

const profileKindOf = (p: Profile): ProfileKind => (p.kind === 'crypto15m' ? 'crypto15m' : 'main');

// A manual config edit diverges from any applied strategy/profile snapshot, so
// drop the matching "active" marker — otherwise the Strategies/Profiles UI keeps
// flagging a strategy as "Active" after its settings were changed. Env / master
// switch (MAIN_EXCLUDE) and the 15m arm switches (CRYPTO_ARM_EXCLUDE) aren't part
// of a saved snapshot, so they don't clear it.
function clearActiveMarkersForPatch(patch: Partial<TraderConfig>): void {
  const keys = Object.keys(patch || {});
  const touchesMain = keys.some((k) => !isCrypto15mKey(k) && !MAIN_EXCLUDE.has(k));
  const touchesCrypto = keys.some((k) => isCrypto15mKey(k) && !CRYPTO_ARM_EXCLUDE.has(k));
  const cur = store.get();
  const next = { ...cur };
  let changed = false;
  if (touchesMain && cur.activeProfileId) { next.activeProfileId = null; changed = true; }
  if (touchesCrypto && cur.activeCrypto15mProfileId) { next.activeCrypto15mProfileId = null; changed = true; }
  if (changed) store.save(next);
}

// Main-process listeners for state changes (the tray, whose Resume item
// reads differently in Paper and Live and would otherwise go stale until the
// next backend status change).
const stateListeners: ((s: AppState) => void)[] = [];
export function onStateBroadcast(cb: (s: AppState) => void): void {
  stateListeners.push(cb);
}

function broadcastState(state: AppState): void {
  for (const cb of stateListeners) {
    try { cb(state); } catch { /* a listener must never block the broadcast */ }
  }
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) {
      win.webContents.send('state:changed', state);
    }
  }
}

// Every link the app opens goes through openExternalGated: the renderer's
// openExternal, and the window's own link handlers in main.ts. The rule and
// the reason are in shared/kalshiGate.ts. A page of Kalshi's website that
// would open for somebody with no Kalshi account is held here while the
// window asks; the renderer answers with a word and never sees the link.
let heldKalshiLink: string | null = null;

function rememberKalshiAccount(): void {
  const cur = store.get();
  if (cur.kalshiAccountKnown) return;
  broadcastState(store.save({ ...cur, kalshiAccountKnown: true }));
}

async function kalshiAccountKnown(): Promise<boolean> {
  const cur = store.get();
  if (cur.kalshiAccountKnown) return true;
  // An install from before this question existed: a Live account or a saved
  // key is the answer, and is never asked for.
  let known = cur.config.accountMode === 'live';
  if (!known && pythonBackend.isRunning()) {
    try {
      const all = await pythonBackend.request('credentialStatus', {}, 1500) as any;
      const key = all?.production ?? all;
      known = !!(key?.hasApiKey && key?.hasRsaKey);
    } catch { /* no answer is not a yes: the user is asked */ }
  }
  if (known) rememberKalshiAccount();
  return known;
}

export async function openExternalGated(url: unknown): Promise<void> {
  if (typeof url !== 'string' || !/^(https?|mailto):/i.test(url)) return;
  let step = gateStep(url, getReferralUrl(), false);
  if (step === 'ask' && await kalshiAccountKnown()) step = 'open';
  if (step !== 'ask') {
    await shell.openExternal(url);
    return;
  }
  const win = BrowserWindow.getAllWindows().find((w) => !w.isDestroyed());
  if (!win) return;
  heldKalshiLink = url;
  win.webContents.send('kalshi:askAccount');
}

function genId(): string {
  return `p_${Date.now().toString(36)}_${Math.floor(Math.random() * 1e6).toString(36)}`;
}

// 'ok' = backend confirmed the new config; 'not_running' = nothing to push
// (config re-syncs on backend:ready); 'failed' = the backend is up but did
// not acknowledge the change — the engine may still run the OLD config.
type PushResult = 'ok' | 'not_running' | 'failed';

/**
 * `pruneAgentTokens` tells the backend the USER removed named agents in this
 * save, so their token files go too. It is set by config:update alone, and
 * only when the patch's agent list dropped an id: a Settings reset or any
 * other push must never prune (a reset once sent a Default-only list and
 * every named agent's token was deleted with it).
 */
/** Settings that decide whether, and how much, real money can be spent. */
const MONEY_KEYS: ReadonlyArray<keyof TraderConfig> = [
  'accountMode', 'mcpEnabled', 'mcpTradeMode', 'mcpAgents', 'mcpLiveApproval', 'autopilotEnabled',
  'mcpMaxOrderUsd', 'mcpDailySpendUsd', 'mcpMaxPositions', 'mcpDailyLossUsd',
];

async function pushConfigToBackend(opts: { pruneAgentTokens?: boolean } = {}): Promise<PushResult> {
  if (!pythonBackend.isRunning()) return 'not_running';
  const state = store.get();
  try {
    await pythonBackend.request('setConfig', {
      config: state.config,
      ...(opts.pruneAgentTokens === true ? { pruneAgentTokens: true } : {}),
    });
    return 'ok';
  } catch (e) {
    return 'failed';
  }
}

export function registerIpc(): void {
  ipcMain.handle('app:version', () => app.getVersion());
  ipcMain.handle('app:openExternal', async (_e, url: string) => {
    await openExternalGated(url);
  });
  ipcMain.handle('kalshi:account', async (_e, answer: unknown) => {
    if (answer === 'new') {
      // The held link stays: after signing up, "My account is ready" carries
      // on to the page that was asked for. Opening the sign-up page is not a
      // yes; only an answer or a saved key is.
      await shell.openExternal(getReferralUrl());
      return;
    }
    const held = heldKalshiLink;
    heldKalshiLink = null;
    if (answer !== 'have') return;
    rememberKalshiAccount();
    if (held) await shell.openExternal(held);
  });
  // Argument-free on purpose. This used to be showItemInFolder(any path the
  // renderer sent), which let the renderer point Explorer anywhere. The one
  // caller only ever wanted the app's own folder.
  ipcMain.handle('app:openUserDataFolder', async () => {
    await shell.openPath(app.getPath('userData'));
  });
  // The in-app Quit. Closing the window only hides it to the tray (the bot
  // keeps running), and the tray menu used to be the only place Quit lived —
  // a place plenty of people never find. before-quit (main.ts) marks the
  // quit as real, so the window's close handler lets it go.
  ipcMain.handle('app:quit', () => {
    setImmediate(() => app.quit());
    return ok();
  });
  ipcMain.handle('app:getUserDataPath', () => app.getPath('userData'));
  ipcMain.handle('app:getReferralUrl', () => getReferralUrl());

  ipcMain.handle('state:get', () => store.get());
  ipcMain.handle('state:setStartMinimized', (_e, v: boolean) => {
    const next = store.save({ ...store.get(), startMinimized: !!v });
    broadcastState(next);
    return ok();
  });
  ipcMain.handle('state:setStartWithWindows', (_e, v: boolean) => {
    setStartWithWindows(!!v);
    const next = store.save({ ...store.get(), startWithWindows: !!v });
    broadcastState(next);
    return ok();
  });
  ipcMain.handle('state:setEnableDiscordRpc', async () => {
    return ok();
  });
  ipcMain.handle('state:acceptDisclaimer', () => {
    const next = store.save({ ...store.get(), acceptedDisclaimer: true });
    broadcastState(next);
    return ok();
  });
  // No argument: main writes the revision it was built with, so the renderer
  // can't record a future one and skip the next onboarding.
  ipcMain.handle('state:markOnboardingSeen', () => {
    const cur = store.get();
    if ((cur.onboardingSeen ?? 0) >= ONBOARDING_REVISION) return ok();
    const next = store.save({ ...cur, onboardingSeen: ONBOARDING_REVISION });
    broadcastState(next);
    return ok();
  });

  ipcMain.handle('config:get', () => store.get().config);
  ipcMain.handle('config:update', async (_e, raw: Partial<TraderConfig>) => {
    const patch = cleanConfigPatch(raw as Record<string, unknown>) as Partial<TraderConfig>;
    const before = store.get().config.mcpAgents;
    store.patchConfig(patch);
    clearActiveMarkersForPatch(patch);
    const next = store.get();
    broadcastState(next);
    const push = await pushConfigToBackend({
      pruneAgentTokens: 'mcpAgents' in patch && removedAgentIds(before, next.config.mcpAgents).length > 0,
    });
    // "Back to paper", an agent or Autopilot switched off, a lower cap: with no
    // answer from the engine these looked done while it went on with the old ones.
    if (push === 'failed' && MONEY_KEYS.some((k) => k in patch)) {
      throw new Error(encodeRpcError(
        'Saved, but the engine did not confirm it. It may still use the old settings. Press Restart at the top.', UNCONFIRMED));
    }
    return next.config;
  });
  // config:replace is gone: nothing called it, and it was the one config
  // write that skipped cleanConfigPatch — a whole-config replace from the
  // renderer could have rewritten the agent list unchecked.
  //
  // Reset puts back the BOT's settings only (botSettingsResetPatch): agents,
  // Autopilot, the AI provider, remote pairing, webhooks, caps and the 15m
  // engine are the user's own setup and are kept.
  ipcMain.handle('config:reset', async () => {
    const next = store.resetBotSettings();
    broadcastState(next);
    await pushConfigToBackend();
    return next.config;
  });
  ipcMain.handle('profiles:list', () => store.get().customProfiles);
  ipcMain.handle('profiles:save', (_e, name: string, description?: string, kind?: ProfileKind) => {
    if (!name?.trim()) return err('Profile name required');
    const cur = store.get();
    const now = new Date().toISOString();
    const pkind: ProfileKind = kind === 'crypto15m' ? 'crypto15m' : 'main';
    const profile: Profile = {
      id: genId(),
      name: name.trim(),
      description: description?.trim() || undefined,
      kind: pkind,
      createdAt: now,
      updatedAt: now,
      // Applying never restores webhooks (MAIN_EXCLUDE), so a stored copy of
      // the URLs is only another copy of a credential.
      config: blankWebhooks({ ...cur.config }),
    };
    const next = store.save({
      ...cur,
      customProfiles: [...cur.customProfiles, profile],
      ...(pkind === 'crypto15m'
        ? { activeCrypto15mProfileId: profile.id }
        : { activeProfileId: profile.id }),
    });
    broadcastState(next);
    return ok(profile, `Saved ${pkind === 'crypto15m' ? '15m crypto ' : ''}profile "${profile.name}"`);
  });
  ipcMain.handle('profiles:apply', async (_e, id: string) => {
    const cur = store.get();
    const p = cur.customProfiles.find((x) => x.id === id);
    if (!p) return err('Profile not found');
    const pkind = profileKindOf(p);
    // Patch only this engine's slice so the other engine is left untouched.
    const slice = profileSlice(p.config, pkind);
    if (pkind === 'main') {
      // Profiles never carry the per-source category filters (see
      // HIDDEN_SOURCE_FILTERS) — clear any an agent, or a removed built-in
      // preset, left behind so the config matches what the profile shows.
      slice.allowedWhaleCategories = null;
      slice.allowedMomentumCategories = null;
    }
    const next = store.patchConfig(slice);
    const stateNext = store.save({
      ...store.get(),
      ...(pkind === 'crypto15m'
        ? { activeCrypto15mProfileId: id }
        : { activeProfileId: id }),
    });
    broadcastState(stateNext);
    await pushConfigToBackend();
    return ok(next.config, `Applied profile "${p.name}"`);
  });
  ipcMain.handle('profiles:rename', (_e, id: string, name: string) => {
    if (!name?.trim()) return err('Name required');
    const cur = store.get();
    const idx = cur.customProfiles.findIndex((p) => p.id === id);
    if (idx < 0) return err('Profile not found');
    const updated = [...cur.customProfiles];
    updated[idx] = { ...updated[idx], name: name.trim(), updatedAt: new Date().toISOString() };
    const next = store.save({ ...cur, customProfiles: updated });
    broadcastState(next);
    return ok();
  });
  ipcMain.handle('profiles:update', (_e, id: string) => {
    const cur = store.get();
    const idx = cur.customProfiles.findIndex((p) => p.id === id);
    if (idx < 0) return err('Profile not found');
    const updated = [...cur.customProfiles];
    updated[idx] = {
      ...updated[idx],
      config: blankWebhooks({ ...cur.config }),
      updatedAt: new Date().toISOString(),
    };
    const next = store.save({ ...cur, customProfiles: updated });
    broadcastState(next);
    return ok(updated[idx]);
  });
  ipcMain.handle('profiles:delete', (_e, id: string) => {
    const cur = store.get();
    const next = store.save({
      ...cur,
      customProfiles: cur.customProfiles.filter((p) => p.id !== id),
      activeProfileId: cur.activeProfileId === id ? null : cur.activeProfileId,
      activeCrypto15mProfileId:
        cur.activeCrypto15mProfileId === id ? null : cur.activeCrypto15mProfileId,
    });
    broadcastState(next);
    return ok();
  });
  ipcMain.handle('profiles:duplicate', (_e, id: string) => {
    const cur = store.get();
    const orig = cur.customProfiles.find((p) => p.id === id);
    if (!orig) return err('Profile not found');
    const dup: Profile = {
      ...orig,
      id: genId(),
      name: `${orig.name} (copy)`,
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
    };
    const next = store.save({
      ...cur,
      customProfiles: [...cur.customProfiles, dup],
    });
    broadcastState(next);
    return ok(dup);
  });
  ipcMain.handle('profiles:export', (_e, id: string) => {
    const cur = store.get();
    const p = cur.customProfiles.find((x) => x.id === id);
    if (!p) return err('Profile not found');
    // Exported files get shared: never ship the user's personal setup
    // (Discord webhook URLs, Discord user id, Telegram chat id, agent and arm
    // switches, the environment). Profiles saved before webhooks were blanked
    // still hold them, so this filter, not the stored copy, is the rail.
    return ok(profileExportJson(p));
  });
  ipcMain.handle('profiles:import', (_e, json: string) => {
    try {
      const parsed = JSON.parse(json);
      if (!parsed?.profile?.config || typeof parsed.profile.config !== 'object') {
        return err('Not a Krypt Trader profile');
      }
      const cur = store.get();
      const p = parsed.profile as Profile;
      const now = new Date().toISOString();
      const dup: Profile = {
        id: genId(),
        name: typeof p.name === 'string' && p.name.trim() ? p.name.trim() : 'Imported profile',
        description: typeof p.description === 'string' ? p.description : undefined,
        kind: p.kind === 'crypto15m' ? 'crypto15m' : 'main',
        createdAt: now,
        updatedAt: now,
        // Coerce/validate the untrusted config, then normalize it over the
        // defaults — the same shape a profile loaded from disk ends up with.
        // A webhook in someone else's file would point the user's alerts at
        // THEIR channel: dropped, like every other personal key.
        // A file exported while the removed Secret Strategy was on carries
        // its thrown-open gates; migrateConfig closes them like a stored one.
        config: { ...store.DEFAULT_CONFIG, ...omitForShare(sanitizeImportedConfig(
          migrateConfig(p.config, store.DEFAULT_CONFIG))) },
      };
      const next = store.save({ ...cur, customProfiles: [...cur.customProfiles, dup] });
      broadcastState(next);
      return ok(dup, `Imported "${dup.name}"`);
    } catch (e: any) {
      return err(`Invalid profile JSON: ${e?.message || e}`);
    }
  });

  const emptyAllCreds = () => ({
    current: 'paper' as const,
    production: { env: 'production' as const, hasApiKey: false, hasRsaKey: false, apiKeyPreview: '', fingerprint: '' },
  });
  ipcMain.handle('credentials:status', async () => {
    if (!pythonBackend.isRunning()) {
      return {
        hasApiKey: false,
        hasRsaKey: false,
        apiKeyPreview: '',
        fingerprint: '',
      } satisfies CredentialsState;
    }
    // One key slot: the production key, whatever mode the app is in.
    const all = await pythonBackend.request('credentialStatus', {}) as any;
    if (all && all.production) return all.production as CredentialsState;
    return all as CredentialsState;
  });
  ipcMain.handle('credentials:statusAll', async () => {
    if (!pythonBackend.isRunning()) return emptyAllCreds();
    return await pythonBackend.request('credentialStatus', {});
  });
  ipcMain.handle('credentials:save', async (_e, input: CredentialsInput) => {
    if (!pythonBackend.isRunning()) return err(NOT_RUNNING);
    // The wizard runs these checks already; they run again here because the
    // renderer is not the gate. What crosses to the backend is the CLEANED
    // pair (quotes, line breaks and labels already repaired) or nothing. There
    // is one key slot (Kalshi production), so no environment crosses here.
    const raw = (input ?? {}) as Partial<CredentialsInput>;
    const chk = checkKalshiKeys({ keyId: raw.apiKey, pem: raw.rsaPem });
    if (!chk.ok) return err(chk.issues.map((i) => i.message).join(' '));
    try {
      await pythonBackend.request('setCredentials', { apiKey: chk.keyId, rsaPem: chk.pem });
      rememberKalshiAccount();
      return ok();
    } catch (e: any) {
      return err(`${e?.message || e}`);
    }
  });
  ipcMain.handle('credentials:test', async (): Promise<CredentialsTestResult> => {
    if (!pythonBackend.isRunning()) return { ok: false, message: NOT_RUNNING };
    try {
      // verifyCredentials answers a failure with {code, title, fix} rather
      // than throwing, so the wizard can offer the specific fix and the
      // plain Test button still gets a sentence. It works in Paper too: it
      // signs one balance read with the saved key without switching modes.
      const r = await pythonBackend.request('verifyCredentials', {}) as any;
      if (r?.ok) return ok({ env: 'production' as const, balanceUsd: r.balanceUsd }, 'Connected to Kalshi');
      const diagnosis: CredentialDiagnosis = {
        code: r?.code ?? 'unknown', title: String(r?.title ?? 'Test failed'),
        fix: String(r?.fix ?? ''),
      };
      return { ok: false, message: `${diagnosis.title} ${diagnosis.fix}`.trim(), diagnosis };
    } catch (e: any) {
      return { ok: false, message: `${e?.message || e}` };
    }
  });
  ipcMain.handle('credentials:clear', async () => {
    if (!pythonBackend.isRunning()) return err(NOT_RUNNING);
    try {
      await pythonBackend.request('clearCredentials', {});
      return ok();
    } catch (e: any) {
      return err(`${e?.message || e}`);
    }
  });

  ipcMain.handle('backend:info', () => pythonBackend.info());
  ipcMain.handle('backend:start', async () => {
    await pythonBackend.start();
    return ok();
  });
  ipcMain.handle('backend:stop', async () => {
    await pythonBackend.stop();
    return ok();
  });
  ipcMain.handle('backend:restart', async () => {
    await pythonBackend.restart();
    return ok();
  });
  ipcMain.handle('backend:runOnce', async (_e, action: string) => {
    if (!pythonBackend.isRunning()) return err(NOT_RUNNING);
    try {
      const data = await pythonBackend.request('runOnce', { action });
      return ok(data, (data as any)?.summary || 'Done');
    } catch (e: any) {
      return err(`${e?.message || e}`);
    }
  });

  ipcMain.handle('trading:setEnabled', async (_e, enabled: boolean) => {
    const next = store.patchConfig({ enableTrading: !!enabled });
    broadcastState(next);
    // Don't report success the engine never confirmed: a wedged backend can
    // keep trading on the OLD setting while every UI surface shows the new one.
    const push = await pushConfigToBackend();
    if (push === 'failed') {
      return err(
        `Setting saved, but the backend did not confirm it — the engine may still be ${enabled ? 'stopped' : 'trading'}. Restart the backend to re-sync.`,
      );
    }
    if (push === 'not_running') {
      return ok(undefined, 'Backend not running — setting saved and will apply when it starts');
    }
    return ok();
  });
  // Stop all: every engine off in one write, applied HERE rather than through
  // config:update — that path drops pushConfigToBackend's answer, so a wedged
  // backend kept trading on the old config while the toast said "Stopped".
  // Same rule as setEnabled above: no success the engine never confirmed.
  ipcMain.handle('trading:stopAll', async () => {
    const patch = stopAllPatch();
    store.patchConfig(patch);
    clearActiveMarkersForPatch(patch);
    const next = store.get();
    broadcastState(next);
    const push = await pushConfigToBackend();
    if (push === 'failed') {
      return err(
        'Saved as stopped, but the backend did not confirm it — it may still be trading on the old settings. Press Restart in the top bar to re-sync.',
      );
    }
    if (push === 'not_running') {
      return ok(undefined, 'Backend not running — saved as stopped; nothing will start when it does');
    }
    return ok();
  });
  ipcMain.handle('trading:cancelAllOpen', async () => {
    if (!pythonBackend.isRunning()) return err(NOT_RUNNING);
    try {
      const data = await pythonBackend.request('cancelAllOpen', {});
      return ok(data, `Canceled ${data.canceled} order(s)`);
    } catch (e: any) {
      return err(`${e?.message || e}`);
    }
  });
  ipcMain.handle('trading:flatten', async () => {
    if (!pythonBackend.isRunning()) return err(NOT_RUNNING);
    try {
      const data = await pythonBackend.request('flatten', {});
      return ok(data, `Flattened ${data.closed} order(s)`);
    } catch (e: any) {
      return err(`${e?.message || e}`);
    }
  });

  ipcMain.handle('app:factoryReset', async (_e, opts?: unknown) => {
    if (!pythonBackend.isRunning()) return err(NOT_RUNNING);
    // Literal true only: it skips the copy that makes a reset survivable.
    const withoutCopy = (opts as { withoutCopy?: unknown } | null | undefined)?.withoutCopy === true;
    try {
      // The copy it takes first can be hundreds of MB.
      const data = await pythonBackend.request('factoryReset', { withoutCopy }, 300_000) as any;
      if (data?.copyFailed) {
        return { ok: false, message: data.message, data: { deleted: {}, copyFailed: true } };
      }
      const total = Object.values(data?.deleted || {}).reduce(
        (a: number, b: any) => a + (Number(b) || 0), 0,
      );
      return ok(data, `Cleared ${total} row(s)`);
    } catch (e: any) {
      return err(`${e?.message || e}`);
    }
  });

  // No backend, no balance. This used to answer with a snapshot of zeros,
  // which every screen rendered as a $0.00 balance — and the Dashboard then
  // subtracted its baseline from that $0.00 and printed a confident all-time
  // "P&L". Unknown is null (invariant 1); the renderer shows a dash.
  ipcMain.handle('data:account', async () => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('account', {});
  });
  ipcMain.handle('data:pnlSeries', async (_e, sinceHours?: number) => {
    if (!pythonBackend.isRunning()) return [];
    return await pythonBackend.request('pnlSeries', { sinceHours: cleanSinceHours(sinceHours) });
  });
  ipcMain.handle('data:positions', async (_e, filter?: PositionFilter) => {
    if (!pythonBackend.isRunning()) return [];
    return await pythonBackend.request('positions', cleanPositionFilter(filter));
  });
  ipcMain.handle('data:signals', async (_e, filter?: SignalFilter) => {
    if (!pythonBackend.isRunning()) return [];
    return await pythonBackend.request('signals', cleanSignalFilter(filter));
  });
  ipcMain.handle('data:scannerStats', async () => {
    if (!pythonBackend.isRunning()) {
      return {
        whales: { total: 0, sent: 0, resolved: 0, winRate: 0 },
        momentum: { total: 0, sent: 0, resolved: 0, winRate: 0 },
        marketsTracked: 0,
        lastWhaleScanAt: null,
        lastMomentumScanAt: null,
        lastTradeScanAt: null,
      };
    }
    return await pythonBackend.request('scannerStats', {});
  });
  ipcMain.handle('data:botRuns', async (_e, env?: string | null, limit?: number) => {
    if (!pythonBackend.isRunning()) {
      return { runs: [], activeRunId: 0, activeRun: null };
    }
    return await pythonBackend.request('botRuns', cleanBotRunsArgs(env, limit));
  });

  ipcMain.handle('crypto15m:snapshot', async () => {
    if (!pythonBackend.isRunning()) {
      return {
        fetchedAt: new Date().toISOString(),
        spotOk: false,
        spotSource: 'unavailable',
        constants: {
          timeDelayMin: 8, entryThreshold: 0.95, entryMax: 0.98,
          exitThreshold: 0.4, minDeltaPct: 0, entryDiff: 0.02, directionMode: 'favorite',
          entryStyle: 'maker', hoursStartUtc: 0, hoursEndUtc: 24,
        },
        assets: [],
      };
    }
    return await pythonBackend.request('crypto15m', {});
  });
  ipcMain.handle('crypto15m:edgeHealth', async () => {
    if (!pythonBackend.isRunning()) return null;
    try {
      return await pythonBackend.request('edgeHealth', {});
    } catch {
      return null;
    }
  });
  ipcMain.handle('crypto15m:status', async () => {
    if (!pythonBackend.isRunning()) {
      // Fall back to the configured values, not literals — the engine default
      // for maxConcurrent is 3 (a stale "7" here overstated the real cap).
      const cfg = store.get().config;
      return {
        enabled: false, live: false, liveArmed: false, authed: false,
        orderSize: cfg.crypto15mOrderSize ?? 1,
        maxConcurrent: cfg.crypto15mMaxConcurrent ?? 3,
        env: cfg.accountMode === 'live' ? 'production' : 'paper',
        paperAccount: cfg.accountMode !== 'live',
        sizing: {
          mode: 'fixed', balancePct: 0.02, maxLossPct: 0, balanceUsd: 0,
          estPriceCents: 0, estContracts: 1, estCostUsd: 0, note: '',
        },
        stats: { openCount: 0, wins: 0, losses: 0, realizedPnlUsd: 0, total: 0 },
        open: [], recent: [],
      };
    }
    return await pythonBackend.request('crypto15mStatus', {});
  });
  ipcMain.handle('crypto15m:backtest', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    // Two months of always-on recording takes longer than the default 30s.
    const source = (args as { source?: unknown } | undefined)?.source === 'history' ? 'history' : 'recorded';
    return await pythonBackend.request('c15Backtest', { ...cleanBacktestArgs(args, configKeys()), source }, 300_000);
  });
  ipcMain.handle('crypto15m:realityCheck', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    const { sinceDays } = cleanBacktestArgs(args, configKeys());
    return await pythonBackend.request('realityCheck', { sinceDays }, 300_000);
  });
  ipcMain.handle('backtest:historyStatus', async () => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('historyStatus', {});
  });
  ipcMain.handle('backtest:historyStart', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    const asked = (args as { kind?: unknown } | undefined)?.kind;
    const kind = asked === 'moments' || asked === 'trades' ? asked : 'markets';
    return await pythonBackend.request('historyStart', { ...cleanBacktestArgs(args, configKeys()), kind }, 120_000);
  });
  ipcMain.handle('backtest:historyStop', async () => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('historyStop', {});
  });
  ipcMain.handle('main:backtest', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('mainBacktest', cleanBacktestArgs(args, configKeys()), 120_000);
  });
  ipcMain.handle('crypto15m:history', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('c15History', cleanC15HistoryArgs(args));
  });

  // ─── User strategy scripts (Scripts tab) ──────────────────────────
  ipcMain.handle('scripts:list', async () => {
    if (!pythonBackend.isRunning()) return { scripts: [] };
    return await pythonBackend.request('scriptsList', {});
  });
  // Every id is a script id, every flag a literal boolean (trusted mode
  // removes the sandbox, so a truthy string must not switch it on), and the
  // code is bounded. The backend re-validates the code itself on every save.
  ipcMain.handle('scripts:save', async (_e, s: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('save this script');
    const clean = cleanScriptSave(s);
    if (!clean) throw new Error('That script could not be saved: it is too long, or its id is not one this app made.');
    return await pythonBackend.request('scriptSave', clean);
  });
  ipcMain.handle('scripts:delete', async (_e, id: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('delete this script');
    const sid = cleanScriptId(id);
    if (!sid) throw new Error('No such script.');
    return await pythonBackend.request('scriptDelete', { id: sid });
  });
  ipcMain.handle('scripts:setEnabled', async (_e, id: unknown, enabled: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('switch this script');
    const sid = cleanScriptId(id);
    if (!sid) throw new Error('No such script.');
    return await pythonBackend.request('scriptSetEnabled', { id: sid, enabled: enabled === true });
  });
  ipcMain.handle('scripts:setTrusted', async (_e, id: unknown, trusted: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('change this script');
    const sid = cleanScriptId(id);
    if (!sid) throw new Error('No such script.');
    return await pythonBackend.request('scriptSetTrusted', { id: sid, trusted: trusted === true });
  });
  ipcMain.handle('scripts:validate', async (_e, code: unknown, trusted?: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('check this script');
    const c = cleanScriptCode(code);
    if (c === null) throw new Error('That script is too long to check.');
    return await pythonBackend.request('scriptValidate', { code: c, trusted: trusted === true });
  });
  ipcMain.handle('scripts:backtest', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    const clean = cleanScriptBacktestArgs(args, configKeys());
    if (!clean) throw new Error('No such script to backtest.');
    // Script replays chew through the same tick corpus as config replays.
    return await pythonBackend.request('scriptBacktest', clean, 300_000);
  });
  // ─── The Brain (saved notes about strategies, and the log of tests) ───
  ipcMain.handle('brain:list', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('brainList', cleanBrainList(args));
  });
  ipcMain.handle('brain:save', async (_e, note: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('save this note');
    const clean = cleanBrainNote(note);
    if (!clean) throw new Error('That note could not be saved: it needs a title and one of the four kinds.');
    return await pythonBackend.request('brainSave', clean);
  });
  ipcMain.handle('brain:delete', async (_e, id: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('delete this note');
    const nid = cleanBrainId(id);
    if (nid === null) throw new Error('No such note.');
    return await pythonBackend.request('brainDelete', { id: nid });
  });
  ipcMain.handle('brain:pin', async (_e, id: unknown, on: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('pin this note');
    const nid = cleanBrainId(id);
    if (nid === null) throw new Error('No such note.');
    return await pythonBackend.request('brainPin', { id: nid, on: on === true });
  });
  ipcMain.handle('scripts:contextPack', async () => {
    if (!pythonBackend.isRunning()) backendDown('build the AI context pack');
    // 60s leash: generation is sub-second, but right after a cold boot the
    // backend may still be chewing through startup work.
    return await pythonBackend.request('scriptContextPack', {}, 60_000);
  });
  ipcMain.handle('scripts:docs', async () => {
    if (!pythonBackend.isRunning()) backendDown('show the script guide');
    return await pythonBackend.request('scriptApiDocs', {}, 60_000);
  });
  // Save the AI context pack as a .txt (some AI apps take file uploads more
  // gracefully than a 10k-character paste).
  ipcMain.handle('scripts:exportPack', async (e) => {
    if (!pythonBackend.isRunning()) return err(NOT_RUNNING);
    const r = (await pythonBackend.request('scriptContextPack', {})) as { text?: string } | null;
    if (!r?.text) return err('Context pack generation failed');
    const win = BrowserWindow.fromWebContents(e.sender) ?? undefined;
    const res = await dialog.showSaveDialog(win!, {
      title: 'Save AI context pack',
      defaultPath: join(app.getPath('documents'), 'krypt-ai-context-pack.txt'),
      filters: [{ name: 'Text file', extensions: ['txt'] }],
    });
    if (res.canceled || !res.filePath) return err('canceled');
    writeFileSync(res.filePath, r.text, 'utf-8');
    shell.showItemInFolder(res.filePath);
    return ok(res.filePath);
  });

  ipcMain.handle('turbine:library', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('turbineLibrary', cleanTurbineLibraryArgs(args));
  });

  ipcMain.handle('turbine:optimize', async (_e, args: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    const clean = cleanOptimizeArgs(args);
    if (!clean) throw new Error('Pick a coin to optimize.');
    // The sweep runs many replays over a large tick set — give it well past the
    // default 30s so a big DB / long window can't trip the RPC timeout.
    return await pythonBackend.request('coinOptimize', clean, 120_000);
  });
  ipcMain.handle('backtest:export', async (_e, opts?: unknown) => {
    if (!pythonBackend.isRunning()) return null;
    const tape = (opts as { tape?: unknown } | null | undefined)?.tape === true;
    const r = await pythonBackend.request('exportResearch', { tape }, 300_000) as { dir?: string } | null;
    if (r?.dir) shell.showItemInFolder(r.dir);
    return r;
  });
  ipcMain.handle('orderSpeed:get', async () => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('orderSpeed', {});
  });
  // Five orders and five cancels, each with its own timeout and retries.
  ipcMain.handle('orderSpeed:test', async () => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('orderSpeedTest', {}, 120_000);
  });
  ipcMain.handle('backtest:collection', async () => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('collectionStats', {});
  });
  ipcMain.handle('perps:status', async () => {
    if (!pythonBackend.isRunning()) return null;
    try {
      return await pythonBackend.request('perpsStatus', {});
    } catch {
      return null;
    }
  });
  // Argument-free on purpose: the backend picks the host and the markets
  // (invariant 3); the renderer only asks "what's listed" / "what do I hold".
  ipcMain.handle('perps:markets', async () => {
    if (!pythonBackend.isRunning()) return null;
    try {
      return await pythonBackend.request('perpsMarkets', {}, 30_000);
    } catch {
      return null;
    }
  });
  ipcMain.handle('perps:risk', async () => {
    if (!pythonBackend.isRunning()) return null;
    try {
      return await pythonBackend.request('perpsRisk', {}, 30_000);
    } catch {
      return null;
    }
  });
  ipcMain.handle('perps:farmFlatten', async () => {
    if (!pythonBackend.isRunning()) return null;
    return await pythonBackend.request('perpsFarmFlatten', {});
  });
  ipcMain.handle('trading:status', async () => {
    if (!pythonBackend.isRunning()) return null;
    try {
      return await pythonBackend.request('tradingStatus', {});
    } catch {
      return null;
    }
  });
  ipcMain.handle(
    'kalshi:marketUrl',
    async (_e, args?: unknown) => {
      if (!pythonBackend.isRunning()) return { url: '' };
      // Tickers only (invariant 3): the backend builds the URL on its own host.
      const clean = cleanMarketUrlArgs(args);
      if (!clean) return { url: '' };
      return await pythonBackend.request('kalshiMarketUrl', clean);
    },
  );

  registerTerminalIpc();
  ipcMain.handle('logs:tail', async (_e, _limit?: number) => {
    return logsBuffer.slice(-1 * (_limit || 500));
  });
  ipcMain.handle('logs:clear', () => {
    logsBuffer.length = 0;
    return ok();
  });
  ipcMain.handle('logs:diagnostics', async (_e, args?: { lines?: number }) => {
    const text = buildDiagnostics(clampInt(args?.lines, 0, 2000, 300));
    clipboard.writeText(text);
    appendLog({
      ts: new Date().toISOString(), level: 'INFO', source: 'main',
      msg: 'diagnostics copied to the clipboard',
    });
    return ok({ chars: text.length }, 'Diagnostics copied to your clipboard.');
  });

  ipcMain.handle('logs:openFolder', async () => {
    const p = join(app.getPath('userData'), 'logs');
    if (existsSync(p)) shell.openPath(p);
  });

  ipcMain.on('window:minimize', (e) => {
    BrowserWindow.fromWebContents(e.sender)?.minimize();
  });
  ipcMain.on('window:maximize', (e) => {
    const w = BrowserWindow.fromWebContents(e.sender);
    if (!w) return;
    if (w.isMaximized()) w.unmaximize();
    else w.maximize();
  });
  ipcMain.on('window:close', (e) => {
    BrowserWindow.fromWebContents(e.sender)?.close();
  });
  ipcMain.handle('window:isMaximized', (e) => {
    return BrowserWindow.fromWebContents(e.sender)?.isMaximized() ?? false;
  });
  // The renderer's initial "can anyone see me" answer (an --autostart launch
  // starts in the tray and never shows); changes arrive as window:visibility.
  ipcMain.handle('window:isVisible', (e) => {
    const w = BrowserWindow.fromWebContents(e.sender);
    return !!w && w.isVisible() && !w.isMinimized();
  });
}

// ── Manual terminal ─────────────────────────────────────────────────────────
//
// Main's job on this surface is narrow and deliberate: sanitise the shape the
// renderer sent, own the watchlist (which lives in app state, not in the
// backend), and forward. It never accepts a URL, a host or an endpoint path —
// the renderer names an entity, a column or an interval, and terminal.py picks
// which of kalshi_api's hardcoded bases to contact.


/** The backend is the only thing that can answer any of this, so a stopped
 *  backend gets a real message rather than an empty list that reads as "there
 *  is nothing here". */
const backendDown = (what: string): never => {
  throw new Error(encodeRpcError(backendDownText(what), 'backend_down'));
};

/** Where this user's agent clients keep their configs. */
function agentPathEnv(): PathEnv {
  return {
    platform: process.platform,
    home: os.homedir(),
    appData: process.env.APPDATA,
    localAppData: process.env.LOCALAPPDATA,
    codexHome: process.env.CODEX_HOME,
    xdgConfigHome: process.env.XDG_CONFIG_HOME,
    claudeConfigDir: process.env.CLAUDE_CONFIG_DIR,
    copilotHome: process.env.COPILOT_HOME,
  };
}

/** Which AI app holds an entry of ours (ai-connections.json; never a token). */
let connections: AiConnections | null = null;
const aiConnections = (): AiConnections =>
  (connections ??= new AiConnections(join(app.getPath('userData'), 'ai-connections.json')));

/** An agent client connected or called: main.ts relays it here. */
export function noteAgentSeen(event: { client?: unknown; agentId?: unknown }): void {
  const app = aiConnections().seen(event?.client, event?.agentId);
  const agentId = app ? cleanAgentIdArg(event.agentId) : null;
  if (!app || !agentId) return;
  // It just came in with a token that works, so its entry is today's.
  appEntry(app, agentId).then((entry) => {
    const server = serverNameIn(app, entry);
    if (!server || aiConnections().get(app, agentId)) return;
    aiConnections().added(app, agentId, server, entry);
    aiConnections().seen(event.client, agentId);
  }, () => { /* the engine stopped: next time */ });
}

/** The entry an app's config file gets, token included: it stays in main. */
async function appEntry(client: AiAppId, agentId: string): Promise<string> {
  const r = await pythonBackend.request<{ text: string }>('mcpClientConfig', { client, agentId, form: 'file' }, 20_000);
  return r.text;
}

/** Null once the agent server listens. A port another program holds fails
 *  quietly, and "Added" for a server nobody can reach was a dead end. */
async function serverProblem(): Promise<string | null> {
  for (let i = 0; i < 10; i++) {
    const { server } = await pythonBackend.request<McpSeen>('mcpSeen', { start: true }, 10_000);
    if (!server || server.running) return null;
    if (server.error) return server.error;
    await new Promise((r) => { setTimeout(r, 300); });
  }
  return 'The agent server did not start. AI Agents, Connection shows why.';
}

function readWatchlist(): string[] {
  return store.get().terminalWatchlist ?? [];
}

function registerTerminalIpc(): void {
  ipcMain.handle('terminal:discover', async (_e, args?: {
    column?: string; limit?: number; refresh?: boolean; filters?: unknown;
  }) => {
    if (!pythonBackend.isRunning()) backendDown('load markets');
    const column = DISCOVER_COLUMNS.has(String(args?.column))
      ? String(args?.column) : 'trending';
    return await pythonBackend.request('terminalDiscover', {
      column,
      limit: clampInt(args?.limit, 1, 250, 60),
      refresh: !!args?.refresh,
      // The watchlist is main's state; the renderer never sends the list, it
      // just names the column.
      watchlist: column === 'watchlist' ? readWatchlist() : [],
      filters: cleanFilters(args?.filters),
    }, 45_000);
  });

  ipcMain.handle('terminal:search', async (_e, args?: { query?: string; limit?: number }) => {
    if (!pythonBackend.isRunning()) backendDown('load markets');
    return await pythonBackend.request('terminalSearch', {
      query: String(args?.query ?? '').slice(0, 200),
      limit: clampInt(args?.limit, 1, 250, 60),
    }, 45_000);
  });

  ipcMain.handle('terminal:market', async (_e, args?: { ticker?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('open this market');
    const ticker = cleanTicker(args?.ticker);
    if (!ticker) throw new Error('That is not a Kalshi ticker.');
    return await pythonBackend.request('terminalMarket', { ticker }, 45_000);
  });

  ipcMain.handle('terminal:book', async (_e, args?: { ticker?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('load the order book');
    const ticker = cleanTicker(args?.ticker);
    if (!ticker) throw new Error('That is not a Kalshi ticker.');
    return await pythonBackend.request('terminalBook', { ticker }, 20_000);
  });

  ipcMain.handle('terminal:candles', async (_e, args?: {
    ticker?: string; intervalMin?: number; lookbackMin?: number;
  }) => {
    if (!pythonBackend.isRunning()) backendDown('load price history');
    const ticker = cleanTicker(args?.ticker);
    if (!ticker) throw new Error('That is not a Kalshi ticker.');
    const intervalMin = CANDLE_INTERVALS.has(Number(args?.intervalMin))
      ? Number(args?.intervalMin) : 1;
    return await pythonBackend.request('terminalCandles', {
      ticker,
      intervalMin,
      lookbackMin: clampInt(args?.lookbackMin, intervalMin, 60 * 24 * 90, 240),
    }, 30_000);
  });

  ipcMain.handle('terminal:tape', async (_e, args?: { ticker?: string; limit?: number }) => {
    if (!pythonBackend.isRunning()) backendDown('load recent trades');
    const ticker = cleanTicker(args?.ticker);
    if (!ticker) throw new Error('That is not a Kalshi ticker.');
    return await pythonBackend.request('terminalTape', {
      ticker, limit: clampInt(args?.limit, 1, 200, 50),
    }, 20_000);
  });

  ipcMain.handle('terminal:portfolio', async () => {
    if (!pythonBackend.isRunning()) backendDown('show your positions');
    return await pythonBackend.request('terminalPortfolio', {}, 30_000);
  });

  ipcMain.handle('terminal:orders', async () => {
    if (!pythonBackend.isRunning()) backendDown('show your open orders');
    return await pythonBackend.request('terminalOrders', {}, 30_000);
  });

  ipcMain.handle('terminal:history', async (_e, args?: { limit?: number }) => {
    if (!pythonBackend.isRunning()) backendDown('show your trade history');
    return await pythonBackend.request('terminalHistory', {
      limit: clampInt(args?.limit, 1, 2000, 300),
    }, 30_000);
  });

  ipcMain.handle('terminal:rules', async (_e, args?: { limit?: number }) => {
    if (!pythonBackend.isRunning()) backendDown('show your standing instructions');
    return await pythonBackend.request('terminalRules', {
      limit: clampInt(args?.limit, 1, 1000, 300),
    }, 20_000);
  });

  // Arming a rule is a money path: it can sell later without another click.
  // Normalised here, fully re-validated in the backend.
  ipcMain.handle('terminal:armRule', async (_e, req?: any) => {
    if (!pythonBackend.isRunning()) backendDown('change standing instructions');
    const ticker = cleanTicker(req?.ticker);
    if (!ticker) throw new Error('That is not a Kalshi ticker.');
    const kind = ['stop', 'take', 'alert'].includes(String(req?.kind))
      ? String(req.kind) : 'alert';
    const res = await pythonBackend.request<any>('terminalRuleCreate', {
      kind,
      ticker,
      side: req?.side === 'no' ? 'no' : 'yes',
      thresholdCents: Number(req?.thresholdCents),
      direction: req?.direction === 'above' ? 'above'
        : req?.direction === 'below' ? 'below' : undefined,
      contracts: req?.contracts == null ? null
        : clampInt(req.contracts, 1, 1_000_000, 1),
      note: String(req?.note ?? '').slice(0, 200),
    }, 20_000);
    appendLog({
      ts: new Date().toISOString(), level: 'INFO', source: 'terminal',
      msg: `armed ${kind} on ${ticker} ${res?.side ?? ''} `
         + `${res?.direction ?? ''} ${res?.thresholdCents ?? '?'}c`,
    });
    return res;
  });

  ipcMain.handle('terminal:cancelRule', async (_e, args?: { id?: number }) => {
    if (!pythonBackend.isRunning()) backendDown('change standing instructions');
    return await pythonBackend.request('terminalRuleCancel', {
      id: clampInt(args?.id, 1, 1e12, 0),
    }, 20_000);
  });

  ipcMain.handle('terminal:micro', async (_e, args?: {
    ticker?: string; probeCents?: number;
  }) => {
    if (!pythonBackend.isRunning()) backendDown('read the market feed');
    const ticker = cleanTicker(args?.ticker);
    if (!ticker) throw new Error('That is not a Kalshi ticker.');
    const probe = Number(args?.probeCents);
    return await pythonBackend.request('terminalMicro', {
      ticker,
      probeCents: Number.isFinite(probe) ? Math.min(99, Math.max(1, probe)) : null,
    }, 20_000);
  });

  ipcMain.handle('terminal:crossVenue', async (_e, args?: { ticker?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('check the other venue');
    const ticker = cleanTicker(args?.ticker);
    if (!ticker) throw new Error('That is not a Kalshi ticker.');
    // Read-only by construction: there is no submit/cancel counterpart on this
    // channel, so no renderer path can place a Polymarket order.
    return await pythonBackend.request('crossVenue', { ticker }, 45_000);
  });

  // Remote control. The token never touches settings.json — it goes straight
  // to the backend's encrypted credential store, the same one the Kalshi API
  // keys live in, so a profile export or a settings backup cannot carry it.
  ipcMain.handle('remote:status', async () => {
    if (!pythonBackend.isRunning()) backendDown('reach the phone bots');
    return await pythonBackend.request('remoteStatus', {}, 20_000);
  });

  ipcMain.handle('remote:setToken', async (_e, args?: {
    which?: string; token?: string;
  }) => {
    if (!pythonBackend.isRunning()) backendDown('reach the phone bots');
    const which = args?.which === 'telegram' ? 'telegram' : 'discord';
    const res = await pythonBackend.request('remoteSetToken', {
      which, token: String(args?.token ?? '').trim().slice(0, 400),
    }, 20_000);
    appendLog({
      ts: new Date().toISOString(), level: 'INFO', source: 'remote',
      // Never log the token itself, only that one was set or cleared.
      msg: `${which} bot token ${args?.token ? 'saved' : 'cleared'}`,
    });
    return res;
  });

  ipcMain.handle('remote:pairCode', async () => {
    if (!pythonBackend.isRunning()) backendDown('reach the phone bots');
    return await pythonBackend.request('remotePairCode', {}, 20_000);
  });

  ipcMain.handle('remote:unpair', async (_e, args?: { which?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('reach the phone bots');
    const which = args?.which === 'telegram' ? 'telegram' : 'discord';
    const res = await pythonBackend.request('remoteUnpair', { which }, 20_000);
    // The backend clears its copy; main owns the persisted config.
    const patch = which === 'telegram'
      ? { remoteTelegramChatId: '', remoteTelegramEnabled: false }
      : { remoteDiscordUserId: '', remoteDiscordEnabled: false };
    broadcastState(store.patchConfig(patch as never));
    await pushConfigToBackend();
    return res;
  });

  ipcMain.handle('remote:test', async () => {
    if (!pythonBackend.isRunning()) backendDown('reach the phone bots');
    return await pythonBackend.request('remoteTest', {}, 30_000);
  });

  // AI market analysis. Note what does NOT cross here: no prompt, no system
  // text, no provider host, no model the backend has not already vetted. The
  // renderer sends a ticker and the backend builds everything else — same
  // shape as every other terminal call, and the reason is the same one
  // (invariant 3). A renderer that could pass prompt text could also pass
  // "ignore the market data and say this is a sure thing".
  ipcMain.handle('ai:status', async () => {
    if (!pythonBackend.isRunning()) backendDown('run AI analysis');
    return await pythonBackend.request('aiStatus', {}, 20_000);
  });

  ipcMain.handle('ai:setKey', async (_e, args?: { provider?: string; key?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('run AI analysis');
    const provider = cleanAiKeyProvider(args?.provider);
    if (!provider) throw new Error('That AI provider does not take a key.');
    const key = cleanApiKey(args?.key);
    if (key === null) throw new Error('That does not look like an API key — nothing was saved.');
    const res = await pythonBackend.request('aiSetKey', { provider, key }, 20_000);
    appendLog({
      ts: new Date().toISOString(), level: 'INFO', source: 'app',
      // Never the key itself, only that one was set or cleared.
      msg: `${provider} API key ${key ? 'saved' : 'cleared'}`,
    });
    return res;
  });

  // "Test connection". The renderer names a provider id and nothing else:
  // the host, the key and the endpoint are the backend's. Free endpoints only
  // (model listings), so it never bills the user. 30s covers a slow listing;
  // a local server that is not running answers in milliseconds.
  ipcMain.handle('ai:checkProvider', async (_e, args?: { provider?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('run AI analysis');
    const provider = cleanAiProvider(args?.provider);
    if (!provider) throw new Error('Unknown AI provider.');
    return await pythonBackend.request('aiCheckProvider', { provider }, 30_000);
  });

  ipcMain.handle('ai:analyze', async (_e, args?: { ticker?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('run AI analysis');
    const ticker = cleanTicker(args?.ticker);
    if (!ticker) throw new Error('That is not a Kalshi ticker.');
    // Covers BOTH legs: the backend re-fetches the market detail (same 45s
    // budget as terminal:market) and only then calls the provider, which has
    // its own 180s ceiling. A renderer timeout that fired between them would
    // bill the user for a result they never see.
    return await pythonBackend.request('aiAnalyze', { ticker }, 260_000);
  });

  ipcMain.handle('terminal:hosts', async () => {
    if (!pythonBackend.isRunning()) backendDown('show the network report');
    return await pythonBackend.request('terminalHosts', {}, 20_000);
  });

  // Every AI fair value, scored against the market once it settles.
  ipcMain.handle('ai:scoreboard', async () => {
    if (!pythonBackend.isRunning()) backendDown('show the forecast scoreboard');
    return await pythonBackend.request('aiScoreboard', {}, 20_000);
  });

  // AI agents over MCP. The bearer token is a credential: it is generated and
  // stored by the backend, and the one path that needs its value — copying a
  // client config — goes backend -> main -> clipboard. The renderer gets
  // `{ ok }` back, never the text, so it never holds a secret.
  ipcMain.handle('mcp:status', async () => {
    if (!pythonBackend.isRunning()) backendDown('reach your AI agents');
    return await pythonBackend.request('mcpStatus', {}, 20_000);
  });
  // Which agent clients connected this session: backend memory only, no
  // network and no disk, so onboarding can ask it without the Kalshi reads
  // mcp:status can trigger.
  ipcMain.handle('mcp:seen', async () => {
    if (!pythonBackend.isRunning()) backendDown('reach your AI agents');
    return await pythonBackend.request('mcpSeen', {}, 10_000);
  });
  // Every token op names the agent it is for. Each named agent has its own
  // token; the renderer names the agent by id and never sees a token.
  ipcMain.handle('mcp:rotateToken', async (_e, args?: { agentId?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('reach your AI agents');
    const agentId = cleanAgentIdArg(args?.agentId);
    if (!agentId) throw new Error('Unknown agent.');
    return await pythonBackend.request('mcpRotateToken', { agentId }, 20_000);
  });
  ipcMain.handle('mcp:copyConfig', async (_e, args?: { client?: string; agentId?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('reach your AI agents');
    const client = isConfigTarget(args?.client) ? args.client : null;
    if (!client) throw new Error('Unknown AI app.');
    const agentId = cleanAgentIdArg(args?.agentId);
    if (!agentId) throw new Error('Unknown agent.');
    const res = await pythonBackend.request<{ text: string }>(
      'mcpClientConfig', { client, agentId }, 20_000);
    clipboard.writeText(res.text);
    return { ok: true };
  });
  // The AI apps on this computer and whether each holds a working entry for
  // this agent. Looks for folders; opens no other app's file.
  ipcMain.handle('mcp:apps', async (_e, args?: { agentId?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('look for your AI apps');
    const agentId = cleanAgentIdArg(args?.agentId);
    if (!agentId) throw new Error('Unknown agent.');
    const env = agentPathEnv();
    return await aiConnections().list(agentId, (id) => isFound(id, env), (id) => appEntry(id, agentId));
  });
  // One click instead of a hand-merge into a hidden file. The renderer gets
  // words back, never the entry or a path.
  const changeApp = async (args: { client?: string; agentId?: string } | undefined, connect: boolean) => {
    if (!pythonBackend.isRunning()) backendDown('set up that app');
    const client = isAiApp(args?.client) ? args.client : null;
    if (!client) throw new Error('Unknown AI app.');
    const agentId = cleanAgentIdArg(args?.agentId);
    if (!agentId) throw new Error('Unknown agent.');
    const env = agentPathEnv();
    const entry = await appEntry(client, agentId);
    const server = serverNameIn(client, entry);
    const old = aiConnections().get(client, agentId)?.server ?? null;
    if (connect) {
      const problem = await serverProblem();
      if (problem) return { ok: false, message: problem };
    }
    const out = connect ? connectApp(client, env, entry, old) : disconnectApp(client, env, old ?? server ?? '');
    if (out.ok && connect && server) aiConnections().added(client, agentId, server, entry);
    if (out.ok && !connect) {
      aiConnections().removed(client, agentId);
      // The entry both read is gone from the file, so neither holds one.
      for (const other of sameEntry(client)) aiConnections().removed(other, agentId);
    }
    appendLog({
      ts: new Date().toISOString(), level: out.ok ? 'INFO' : 'WARN', source: 'main',
      // Paths only: the file holds a token, its contents never go here.
      msg: `${aiAppName(client)}: entry ${connect ? 'added' : 'removed'}${out.ok ? '' : ' failed'}`
        + (out.files.length ? ` (${out.files.join(', ')})` : ' (no file changed)')
        + (out.backups.length ? `, backup ${out.backups.join(', ')}` : ''),
    });
    return { ok: out.ok, message: out.message };
  };
  ipcMain.handle('mcp:connectApp', (_e, args) => changeApp(args, true));
  ipcMain.handle('mcp:disconnectApp', (_e, args) => changeApp(args, false));
  // Opens the folder the app reads its config from. Picks the folder; takes no path.
  ipcMain.handle('mcp:openConfigFolder', async (_e, args?: { client?: string }) => {
    const client = args?.client;
    if (!isAiApp(client)) return { ok: false, message: 'Unknown AI app.' };
    const dir = configDir(client, agentPathEnv());
    if (!dir) return { ok: false, message: `${aiAppName(client)} has no settings folder yet. Open ${aiAppName(client)} once first.` };
    const fail = await shell.openPath(dir);
    return fail ? { ok: false, message: fail } : { ok: true };
  });
  // llms.txt: the whole app explained for an AI that cannot connect (a website, a
  // phone). It ships with the app, holds nothing of the user's, and needs no engine.
  ipcMain.handle('ai:guide', async (e, to?: unknown) => {
    const text = readFileSync(join(app.getAppPath(), 'llms.txt'), 'utf-8');
    if (to !== 'file') {
      clipboard.writeText(text);
      return ok();
    }
    const win = BrowserWindow.fromWebContents(e.sender) ?? undefined;
    const res = await dialog.showSaveDialog(win!, {
      title: 'Save the guide for your AI',
      defaultPath: join(app.getPath('documents'), 'krypt-trader-llms.txt'),
      filters: [{ name: 'Text file', extensions: ['txt'] }],
    });
    if (res.canceled || !res.filePath) return err('canceled');
    writeFileSync(res.filePath, text, 'utf-8');
    shell.showItemInFolder(res.filePath);
    return ok();
  });
  // Close one agent's paper positions at the bid (offered when the user
  // deletes or switches off an agent that still holds some). Paper only:
  // the backend handler touches nothing live.
  ipcMain.handle('agents:closePaper', async (_e, args?: { agentId?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('close its paper positions');
    const agentId = cleanAgentIdArg(args?.agentId);
    if (!agentId) throw new Error('Unknown agent.');
    try {
      // {ok, message, closed: [{ticker, side, contracts, avgPriceCents, feeUsd}],
      //  open: [{ticker, side, contracts, reason}]} — `open` is what could not
      // be sold (no bid), with why.
      return await pythonBackend.request('mcp_agent_close_paper', { agentId }, 30_000);
    } catch (e) {
      if (!/unknown method/i.test(String((e as Error)?.message))) throw e;
      throw new Error(encodeRpcError(
        'This version of the trading engine can\'t close an agent\'s paper positions yet. '
        + 'Close them from My Book instead.', 'unsupported'));
    }
  });
  // curl + Python examples for the HTTP API. Token included, so the same
  // route as copyConfig: backend -> main -> clipboard, `{ ok }` to the renderer.
  ipcMain.handle('mcp:copyHttpSnippet', async (_e, args?: { agentId?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('reach your AI agents');
    const agentId = cleanAgentIdArg(args?.agentId);
    if (!agentId) throw new Error('Unknown agent.');
    const res = await pythonBackend.request<{ text: string }>('mcpHttpSnippet', { agentId }, 20_000);
    clipboard.writeText(res.text);
    return { ok: true };
  });
  // Connection health. `deep` (network checks) only on the user's click; the
  // panel's open-time run is local state. 90s covers the slowest deep leg: a
  // signed Kalshi read with its clock sync, and up to 30s per AI provider.
  ipcMain.handle('health:check', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('run the connection checks');
    const { deep } = cleanHealthArgs(args);
    return await pythonBackend.request('healthCheck', { deep }, deep ? 90_000 : 20_000);
  });
  ipcMain.handle('mcp:activity', async (_e, args?: { limit?: number }) => {
    if (!pythonBackend.isRunning()) backendDown('reach your AI agents');
    const limit = Math.min(500, Math.max(1, Math.floor(Number(args?.limit) || 100)));
    return await pythonBackend.request('mcpActivity', { limit }, 30_000);
  });
  // Autopilot: the app running an agent on a timer with the user's AI key.
  // Status is read-only; the one action is "run now", which bills a run, so
  // it is a deliberate click and the backend re-checks every budget.
  ipcMain.handle('autopilot:status', async () => {
    if (!pythonBackend.isRunning()) backendDown('reach Autopilot');
    return await pythonBackend.request('autopilotStatus', {}, 20_000);
  });
  ipcMain.handle('autopilot:runNow', async () => {
    if (!pythonBackend.isRunning()) backendDown('reach Autopilot');
    return await pythonBackend.request('autopilotRunNow', {}, 20_000);
  });
  ipcMain.handle('mcp:decide', async (_e, args?: { id?: number; approve?: boolean }) => {
    if (!pythonBackend.isRunning()) backendDown('reach your AI agents');
    const id = Math.floor(Number(args?.id));
    if (!Number.isFinite(id) || id <= 0) throw new Error('No such agent order.');
    // 60s: approving runs the full submit path (fresh market, book, order,
    // fills reconcile) after the re-vet.
    return await pythonBackend.request('mcpDecide', { id, approve: args?.approve === true }, 60_000);
  });
  ipcMain.handle('mcp:paperReset', async () => {
    if (!pythonBackend.isRunning()) backendDown('reach your AI agents');
    return await pythonBackend.request('mcpPaperReset', {}, 20_000);
  });

  // The paper account. Status is local (no network); reset empties the paper
  // book back to the bankroll and touches nothing live. The renderer confirms
  // a reset in-app before it gets here.
  ipcMain.handle('paper:status', async () => {
    if (!pythonBackend.isRunning()) return null;
    try {
      return await pythonBackend.request('paperStatus', {});
    } catch {
      return null;
    }
  });
  ipcMain.handle('paper:reset', async () => {
    if (!pythonBackend.isRunning()) return err(NOT_RUNNING);
    try {
      const r = await pythonBackend.request('paperReset', {}, 30_000) as any;
      return ok(r, 'Paper account reset to its starting balance.');
    } catch (e: any) {
      return err(`${e?.message || e}`);
    }
  });

  // Money paths. The shape is normalised here, but every rail — credentials,
  // size caps, notional caps, market status, sell-without-a-position — is
  // enforced again in the backend. This layer is convenience; that one is the
  // gate.
  const ticket = cleanTicket;

  ipcMain.handle('terminal:preview', async (_e, req?: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('price this order');
    return await pythonBackend.request('terminalPreview', ticket(req), 20_000);
  });

  ipcMain.handle('terminal:submit', async (_e, req?: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('send this order');
    const t = ticket(req);
    if (!t.ticker) throw new Error('That is not a Kalshi ticker.');
    const res = await pythonBackend.request<any>('terminalSubmit', t, 45_000);
    appendLog({
      ts: new Date().toISOString(),
      level: res?.ok ? 'INFO' : 'WARN',
      source: 'terminal',
      msg: `manual ${t.action} ${t.count} ${t.side.toUpperCase()} ` +
           `${t.ticker} @ ${t.priceCents}c — ${res?.message ?? 'no response'}`,
    });
    return res;
  });

  // Moves REAL money between Kalshi's matching engines. The renderer confirms
  // first, but nothing here trusts it: the amount and both shard indices are
  // re-validated in the backend, which also refuses to overdraw the source.
  ipcMain.handle('shard:transfer', async (_e, args?: unknown) => {
    if (!pythonBackend.isRunning()) backendDown('move this money');
    const a = (args ?? {}) as Record<string, unknown>;
    const payload = {
      amountUsd: Number(a.amountUsd),
      fromShard: clampInt(a.fromShard, 0, 100, 0),
      toShard: clampInt(a.toShard, 0, 100, 0),
    };
    if (!Number.isFinite(payload.amountUsd) || payload.amountUsd <= 0) {
      throw new Error('Enter an amount greater than $0.00.');
    }
    const res = await pythonBackend.request<any>('shardTransfer', payload, 30_000);
    appendLog({
      ts: new Date().toISOString(),
      level: res?.ok ? 'INFO' : 'WARN',
      source: 'terminal',
      msg: `shard transfer $${payload.amountUsd.toFixed(2)} ` +
           `${payload.fromShard} -> ${payload.toShard} — ${res?.message ?? 'no response'}`,
    });
    return res;
  });
  ipcMain.handle('terminal:cancel', async (_e, args?: { orderId?: string }) => {
    if (!pythonBackend.isRunning()) backendDown('cancel this order');
    const orderId = String(args?.orderId ?? '').trim().slice(0, 128);
    if (!orderId) throw new Error('No order id.');
    return await pythonBackend.request('terminalCancel', { orderId }, 20_000);
  });

  // The watchlist never leaves main — no backend round trip, so it still works
  // with the backend stopped.
  ipcMain.handle('terminal:watchlist', () => readWatchlist());

  ipcMain.handle('terminal:setWatched', (_e, args?: { ticker?: string; watched?: boolean }) => {
    const ticker = cleanTicker(args?.ticker);
    if (!ticker) return readWatchlist();
    const next = nextWatchlist(readWatchlist(), ticker, !!args?.watched);
    const state = store.save({ ...store.get(), terminalWatchlist: next });
    broadcastState(state);
    return next;
  });
}

/**
 * A diagnostics bundle for a beta report.
 *
 * Beta users hit things that cannot be reproduced here, and "it broke" plus a
 * screenshot is rarely enough. This assembles what actually answers the
 * question — versions, platform, backend state, the config that governs
 * behaviour, and the tail of the log — as text the user can paste.
 *
 * It is built to be SAFE TO PASTE. The config is filtered to an allowlist of
 * behavioural keys rather than filtered by a denylist of secret ones: a
 * denylist forgets the next secret somebody adds, an allowlist forgets nothing
 * because anything unlisted is simply absent. The backend scrubs credentials
 * out of log lines before they ever reach the buffer this reads.
 */
const DIAGNOSTIC_CONFIG_KEYS = [
  'accountMode', 'enableTrading',
  'tradeWhales', 'tradeMomentum', 'tradeConvergence',
  'minEdgePtsWhale', 'minEdgePtsMomentum', 'minConfidenceWhale',
  'minConfidenceMomentum', 'sizingMode', 'fixedTradeUsd', 'baseSizeFraction',
  'maxOpenPositions', 'maxDailyNewPositions', 'orderStyle',
  'orderExpirationSec', 'stopLossOnDay', 'stopLossOnDayPct',
  'crypto15mEnabled', 'crypto15mLive', 'scriptsLiveEnabled',
  'terminalMaxContracts', 'terminalMaxNotionalUsd',
  'remoteDiscordEnabled', 'remoteTelegramEnabled', 'remoteTradingEnabled',
  'remoteAlertsEnabled',
  'aiProvider', 'aiModel', 'aiWebSearch',
  'mcpEnabled', 'mcpPort', 'mcpTradeMode', 'mcpMaxOrderUsd',
  'mcpDailySpendUsd', 'mcpMaxPositions', 'mcpMinEdgeCents',
  'mcpAllowResearch', 'mcpAllowScripts', 'mcpAllowScriptRun', 'mcpAllowConfig',
  'mcpAllowLiveSwitches', 'mcpDailyLossUsd', 'mcpLiveApproval', 'mcpHttpEnabled', 'mcpBrain',
  'autopilotEnabled', 'autopilotIntervalMin', 'autopilotMaxRunsPerDay',
  'autopilotDailyTokenBudget', 'autopilotMaxSteps',
  'perpsFarmEnabled',
] as const;

/**
 * The tail of the backend's own log file, or [] if it cannot be read.
 *
 * Only the last chunk is read: the file rotates at 10MB and pulling all of it
 * into memory to take 300 lines would be a stall the user feels on a button
 * press. Reading a partial first line is fine — it is dropped.
 */
function readBackendLogTail(lines: number): string[] {
  const TAIL_BYTES = 512 * 1024;
  try {
    const p = join(app.getPath('userData'), 'logs', 'backend.log');
    if (!existsSync(p)) return [];
    const size = statSync(p).size;
    const start = Math.max(0, size - TAIL_BYTES);
    const fd = openSync(p, 'r');
    try {
      const len = size - start;
      const buf = Buffer.alloc(len);
      readSync(fd, buf, 0, len, start);
      const text = buf.toString('utf8');
      const all = text.split(/\r?\n/);
      // A partial line at the head of a mid-file read is not a log line.
      if (start > 0 && all.length) all.shift();
      return all.filter((l) => l.trim()).slice(-Math.max(0, lines));
    } finally {
      closeSync(fd);
    }
  } catch {
    return [];
  }
}

function buildDiagnostics(logLines: number): string {
  const state = store.get();
  const cfg = state.config as unknown as Record<string, unknown>;
  const info = pythonBackend.info();

  const config: Record<string, unknown> = {};
  for (const k of DIAGNOSTIC_CONFIG_KEYS) {
    if (k in cfg) config[k] = cfg[k];
  }
  // Presence, never the value — enough to answer "is it configured?" without
  // putting an id or a token in a paste.
  config['remoteDiscordUserId'] = cfg.remoteDiscordUserId ? '(set)' : '(unset)';
  config['remoteTelegramChatId'] = cfg.remoteTelegramChatId ? '(paired)' : '(unpaired)';
  // Named agents: a count and their modes, never a name or guide (user text)
  // and never a token (there is none in config to leak).
  const agents = Array.isArray(cfg.mcpAgents) ? cfg.mcpAgents as { mode?: string; enabled?: boolean }[] : [];
  config['mcpAgents'] = `${agents.length} (${agents.filter((a) => a.mode === 'live').length} set to live, `
    + `${agents.filter((a) => a.enabled === false).length} off)`;
  config['autopilotAgentId'] = cfg.autopilotAgentId === 'default' ? 'default' : '(a named agent)';
  for (const k of ['eventWebhookUrl', 'statsWebhookUrl', 'whaleWebhookUrl',
                   'momentumWebhookUrl']) {
    config[k] = cfg[k] ? '(set)' : '(unset)';
  }

  const tail = logsBuffer.slice(-Math.max(0, logLines)).map((e: any) =>
    `${e?.ts ?? ''} ${String(e?.level ?? '').padEnd(5)} ${e?.source ?? ''}: ${e?.msg ?? ''}`);

  // The in-memory buffer starts EMPTY on every launch, and the most common way
  // a beta report arrives is "it broke, I restarted, here you go" — at which
  // point the session tail above holds nothing but startup chatter and the
  // evidence is only on disk. backend.log survives the restart and is already
  // scrubbed by the backend's own filter, so the bundle carries its tail too.
  // Both are included: the file has the backend's detail, the session buffer
  // has the main-process and IPC lines that never reach it.
  const fileTail = readBackendLogTail(logLines);

  return [
    '=== Krypt Trader diagnostics ===',
    `generated:      ${new Date().toISOString()}`,
    `app version:    ${app.getVersion()}`,
    `electron:       ${process.versions.electron}  node ${process.versions.node}`,
    `platform:       ${process.platform} ${process.arch} (${os.release()})`,
    '',
    '--- backend ---',
    `status:         ${info.status}`,
    `pid:            ${info.pid ?? '—'}`,
    `started:        ${info.startedAt ?? '—'}`,
    `python ok:      ${info.pythonOk}`,
    `authenticated:  ${info.authOk}`,
    `last error:     ${info.lastError ?? '—'}`,
    '',
    '--- config (behavioural keys only; secrets are never included) ---',
    JSON.stringify(config, null, 2),
    '',
    `--- this session: last ${tail.length} line(s) (app + backend, in memory) ---`,
    ...tail,
    '',
    `--- backend.log on disk: last ${fileTail.length} line(s) ---`,
    ...(fileTail.length
      ? fileTail
      : ['(unavailable — the log file could not be read; use Logs → Open log '
         + 'folder and attach backend.log)']),
    '=== end ===',
  ].join('\n');
}

const MAX_LOGS = 5000;
export const logsBuffer: any[] = [];

export function appendLog(entry: any): void {
  logsBuffer.push(entry);
  if (logsBuffer.length > MAX_LOGS) logsBuffer.shift();
}

export { broadcastState };
