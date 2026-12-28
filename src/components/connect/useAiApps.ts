import { useCallback, useEffect, useState } from 'react';
import type { McpToolCallEvent } from '@shared/market';
import { aiAppName, appsBehind, sameEntry, type AiAppId, type AiAppState, type ConfigTarget } from '@shared/aiApps';
import { agentsOf, DEFAULT_AGENT_ID } from '@shared/agents';
import { useApp } from '../../state/AppStateProvider';
import { useToast } from '../../state/ToastProvider';
import { userMessage } from '../../utils/errors';
import type { AppActions } from './AppRow';

/**
 * The AI apps on this computer as one agent sees them, and everything that can
 * be done to a connection. Shared by the page, onboarding and each agent's
 * Connect window, so the live question exists once.
 *
 *  - The token never reaches this window: main writes an app's settings file, or
 *    puts the config on the clipboard. What comes back is words and a state.
 *  - Only a connection from the app itself counts as seen. A written file does not.
 *  - Nothing here changes the trade mode: paper is the default, and "off" is the
 *    user's own choice (or Stop all's). The page offers to switch it back.
 *  - With agent trading live, connecting an app is what lets it place real
 *    orders, so that is asked first, every time.
 */

/** While an app is added and silent, how often to read what the engine saw. */
const CHECK_MS = 5_000;
const LIVE_ASK = 'Agent trading is LIVE. An AI app you connect can place REAL-money orders '
  + '(your approval and limits still apply). Go on?';

export interface AiAppsApi {
  /** null = still looking. */
  apps: AiAppState[] | null;
  /** The app being written right now. */
  busy: AiAppId | null;
  now: number;
  engineDown: boolean;
  /** Agent trading is LIVE. */
  live: boolean;
  /** One after the other. The ids that took; empty = the user said no, or none did. */
  connect: (ids: AiAppId[], ask?: string) => Promise<AiAppId[]>;
  /** The buttons of one app's row. */
  act: AppActions;
  copy: (target: ConfigTarget) => Promise<void>;
  guide: (to: 'clipboard' | 'file') => Promise<void>;
  /** The connection switched back on. False = the user said no. */
  turnOn: () => Promise<boolean>;
  /** Another program has our port: take another one and connect every app again. */
  fixPort: () => Promise<void>;
  fixing: boolean;
  reload: () => Promise<void>;
}

/** The list is open twice at times (setup over the page, an agent's window): a
 *  change made in one has to show in the other. */
const CHANGED = 'krypt:ai-apps';
const changed = (): void => { window.dispatchEvent(new Event(CHANGED)); };

const sleep = (ms: number): Promise<void> => new Promise((r) => { window.setTimeout(r, ms); });

/** Up to three other ports. The one that works, or null (and the old one is put back). */
export async function moveServer(from: number, wait: (ms: number) => Promise<void> = sleep): Promise<number | null> {
  for (let n = 1; n <= 3; n += 1) {
    const port = from + 3 > 65535 ? from - n : from + n;
    await window.krypt.config.update({ mcpPort: port });
    for (let i = 0; i < 10; i += 1) {
      await wait(500);
      const s = await window.krypt.terminal.mcpSeen().catch(() => null);
      if (s?.server?.running) return port;
    }
  }
  await window.krypt.config.update({ mcpPort: from });
  return null;
}

/** Every app of every agent gets the new address: an entry with the old one is
 *  turned away. What went wrong, in the app's own words. */
export async function reconnectAll(agentIds: string[]): Promise<string[]> {
  const failed = new Set<string>();
  for (const agentId of agentIds) {
    const apps = await window.krypt.terminal.mcpApps({ agentId });
    for (const a of apps.filter((x) => x.entry !== 'none')) {
      const r = await window.krypt.terminal.mcpConnectApp({ client: a.id, agentId });
      if (!r.ok) failed.add(r.message);
    }
  }
  return [...failed];
}

export function useAiApps(agentId: string = DEFAULT_AGENT_ID): AiAppsApi {
  const { config, refresh, backend } = useApp();
  const toast = useToast();
  const [apps, setApps] = useState<AiAppState[] | null>(null);
  const [busy, setBusy] = useState<AiAppId | null>(null);
  const [fixing, setFixing] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const engineDown = backend?.status !== 'running';
  const live = config?.mcpTradeMode === 'live';

  const reload = useCallback(async () => {
    try { setApps(await window.krypt.terminal.mcpApps({ agentId })); } catch { /* engine starting: asked again below */ }
  }, [agentId]);
  useEffect(() => {
    if (engineDown) return undefined;
    void reload();
    // Back from installing or opening an AI app.
    const again = (): void => { void reload(); };
    window.addEventListener('focus', again);
    window.addEventListener(CHANGED, again);
    return () => { window.removeEventListener('focus', again); window.removeEventListener(CHANGED, again); };
  }, [engineDown, reload, config?.mcpPort]);

  /** An app showed up. An older sighting does not count for a newer entry. */
  const saw = useCallback((client: string | null | undefined, as: string | null | undefined, when: number) => {
    if (!client || (as && as !== agentId)) return;
    setApps((cur) => {
      if (!cur) return cur;
      const fresh = (a: AiAppState): boolean => when > (a.addedAt ?? 0) && when > (a.seenAt ?? 0);
      const ids = appsBehind(
        client, cur.filter((a) => a.entry === 'current' && a.seenAt === null && fresh(a)).map((a) => a.id),
        (id) => cur.some((a) => a.id === id && a.entry !== 'none'));
      return ids.length ? cur.map((a) => (ids.includes(a.id) && fresh(a) ? { ...a, seenAt: when } : a)) : cur;
    });
  }, [agentId]);
  useEffect(() => window.krypt.terminal.onMcpToolCall?.(
    (d: McpToolCallEvent) => saw(d?.client, d?.agentId, Date.now())), [saw]);

  const loaded = apps !== null;
  const waiting = !!apps?.some((a) => a.entry === 'current' && a.seenAt === null);
  useEffect(() => {
    if (!loaded) return undefined;
    const read = async (): Promise<void> => {
      setNow(Date.now());
      try {
        const s = await window.krypt.terminal.mcpSeen();
        for (const c of s.clients) saw(c.client, c.agentId, c.lastAt);
      } catch { /* engine down: keep waiting */ }
    };
    void read();
    if (!waiting) return undefined;
    const t = window.setInterval(() => { void read(); }, CHECK_MS);
    return () => window.clearInterval(t);
  }, [loaded, waiting, saw]);

  const ensureServer = async (ask?: string): Promise<boolean> => {
    const text = [ask, live ? LIVE_ASK : ''].filter(Boolean).join('\n\n');
    if (text && !window.confirm(text)) return false;
    if (!config?.mcpEnabled) {
      await window.krypt.config.update({ mcpEnabled: true });
      await refresh.state();
    }
    return true;
  };

  /** One after the other: two apps can share a file. */
  const connect = async (ids: AiAppId[], ask?: string): Promise<AiAppId[]> => {
    const took: AiAppId[] = [];
    try {
      if (!(await ensureServer(ask))) return took;
      const told = new Set<string>();        // one taken port is one message, not seven
      for (const id of ids) {
        setBusy(id);
        const r = await window.krypt.terminal.mcpConnectApp({ client: id, agentId });
        if (r.ok) took.push(id);
        else if (!told.has(r.message)) toast.push(r.message, 'error', 12_000);
        told.add(r.message);
      }
    } catch (e) {
      toast.error(userMessage(e));
    } finally {
      setBusy(null);
      setNow(Date.now());
      await reload();
      changed();
    }
    return took;
  };

  const copy = async (client: ConfigTarget): Promise<void> => {
    try {
      if (!(await ensureServer())) return;
      await window.krypt.terminal.mcpCopyConfig({ client, agentId });
      toast.success('Copied. It holds a password for this app, so do not post it anywhere.');
    } catch (e) {
      toast.error(userMessage(e));
    }
  };

  const act: AppActions = {
    connect: (id) => void connect([id]),
    copy: (id) => void copy(id),
    remove: (id) => {
      const name = aiAppName(id);
      // One entry in one file serves both: it cannot be taken from one alone.
      const also = sameEntry(id).map(aiAppName).join(', ');
      const ask = also
        ? `Remove Krypt Trader from ${name}? ${also} reads the same settings, so it goes from there too. Only our entry goes, and a backup of the settings is kept.`
        : `Remove Krypt Trader from ${name}? Only our entry goes, and a backup of its settings is kept.`;
      if (!window.confirm(ask)) return;
      setBusy(id);
      window.krypt.terminal.mcpDisconnectApp({ client: id, agentId }).then(
        (r) => (r.ok ? toast.success(`Removed. Restart ${name}.`) : toast.push(r.message, 'error', 12_000)),
        (e) => toast.error(userMessage(e)),
      ).finally(() => { setBusy(null); changed(); });
    },
    openFolder: (id) => {
      window.krypt.terminal.mcpOpenConfigFolder({ client: id }).then(
        (r) => { if (!r.ok && r.message) toast.warn(r.message); }, (e) => toast.error(userMessage(e)));
    },
  };

  const guide = async (to: 'clipboard' | 'file'): Promise<void> => {
    try {
      const r = await window.krypt.terminal.aiGuide(to);
      if (r.ok && to === 'clipboard') toast.success('Copied. Paste it into any AI chat, then ask your question.');
      else if (!r.ok && r.message !== 'canceled') toast.error(r.message ?? 'That did not work.');
    } catch (e) {
      toast.error(userMessage(e));
    }
  };

  const turnOn = async (): Promise<boolean> => {
    try {
      return await ensureServer();
    } catch (e) {
      toast.error(userMessage(e));
      return false;
    }
  };

  const fixPort = async (): Promise<void> => {
    if (live && !window.confirm(LIVE_ASK)) return;
    setFixing(true);
    try {
      const port = await moveServer(config?.mcpPort ?? 47821);
      const failed = port === null ? [] : await reconnectAll(agentsOf(config).map((a) => a.id));
      await refresh.state();
      if (port === null) toast.push('That did not work. Open Connection and pick another port.', 'error', 12_000);
      else if (failed.length) toast.push(failed[0], 'error', 12_000);
      else toast.success('Fixed. Now restart your AI app.');
    } catch (e) {
      toast.error(userMessage(e));
    } finally {
      setFixing(false);
      changed();
    }
  };

  return { apps, busy, now, engineDown, live, connect, act, copy, guide, turnOn, fixPort, fixing, reload };
}
