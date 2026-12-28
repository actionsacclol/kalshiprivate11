import { useMemo, useState } from 'react';
import { Copy, FileDown } from 'lucide-react';
import { AI_APPS, aiAppName, RECOMMENDED_APP, RECOMMENDED_APP_URL, type AiAppId, type AiAppState } from '@shared/aiApps';
import { DEFAULT_AGENT_ID } from '@shared/agents';
import { useApp } from '../state/AppStateProvider';
import { AppRow, LATE_MS } from './connect/AppRow';
import { RecommendedChip, RecommendedWhy } from './connect/Recommended';
import type { AiAppsApi } from './connect/useAiApps';
import { GlassButton } from './glass/GlassButton';

/**
 * "Which AI do you use?": the apps found on this computer, one button each, and
 * a way in for someone who has none. Used by the AI Agents page, onboarding and
 * each agent's Connect window. What a button does is in connect/useAiApps.ts.
 */

const SHOWN = 3;
/** The one we recommend, then what most people have; the rest in the order of the list. */
const FIRST: AiAppId[] = [RECOMMENDED_APP, 'claude-desktop', 'codex', 'claude-code'];
const place = (id: AiAppId): number => {
  const i = FIRST.indexOf(id);
  return i >= 0 ? i : FIRST.length + AI_APPS.findIndex((a) => a.id === id);
};

export function ConnectAgent({ api, agentId = DEFAULT_AGENT_ID, onAutopilot, onConnected }: {
  api: AiAppsApi;
  /** Which named agent the app connects AS (its token, its server name). */
  agentId?: string;
  /** Without it there is no Autopilot row: the window of one agent. */
  onAutopilot?: () => void;
  /** At least one app was connected. */
  onConnected?: (ids: AiAppId[]) => void;
}) {
  const { config } = useApp();
  const [all, setAll] = useState(false);
  const { apps, busy, engineDown, live, connect, act, now } = api;
  const off = engineDown || busy !== null;
  const agentOff = config?.mcpAgents?.find((a) => a.id === agentId)?.enabled === false;

  const { here, ready } = useMemo(() => {
    const list = (apps ?? []).filter((a) => a.found || a.entry !== 'none' || a.seenAt !== null)
      .sort((a, b) => place(a.id) - place(b.id));
    return { here: list, ready: list.filter((a) => a.entry === 'none' && a.seenAt === null) };
  }, [apps]);
  const open = all || here.length <= SHOWN;
  const rows = open ? here : here.slice(0, SHOWN);
  const nothing = apps !== null && here.length === 0;
  // Not on this computer: say where to get it. Once installed and opened it is the first row.
  const getIt = apps !== null && !here.some((a) => a.id === RECOMMENDED_APP);

  const pick = async (ids: AiAppId[], ask?: string): Promise<void> => {
    const took = await connect(ids, ask);
    if (took.length) onConnected?.(took);
  };

  return (
    <div className="space-y-4" data-testid="connect-pick">
      <div>
        <h3 className="text-base font-semibold text-white">Which AI do you use?</h3>
        {live ? (
          <p role="note" data-testid="connect-live-note" className="mt-1 text-sm text-krypt-loss">
            Agent trading is LIVE. An AI you connect here can spend real money.
          </p>
        ) : (
          <p className="mt-1 text-sm text-krypt-muted">Press Connect. Your AI gets real prices and practice money.</p>
        )}
      </div>

      {engineDown && (
        <p role="note" data-testid="connect-engine-down" className="text-xs text-krypt-warn">
          Krypt Trader&apos;s engine is not running yet. If this stays, press Restart at the top.
        </p>
      )}
      {agentOff && (
        <p role="note" data-testid="connect-agent-off" className="text-xs text-krypt-warn">
          This agent is switched off. Apps you connect here are turned away until you switch it on.
        </p>
      )}

      {getIt && (
        <div className="krypt-flat flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3" data-testid="connect-recommended">
          <div className="min-w-[14rem] flex-1">
            <div className="text-sm text-white">{aiAppName(RECOMMENDED_APP)}<RecommendedChip /></div>
            <p className="text-xs leading-relaxed text-krypt-dim">
              <RecommendedWhy /> Install it and open it once, then come back here to connect it.
            </p>
          </div>
          <button
            type="button" className="krypt-btn-default text-xs"
            onClick={() => void window.krypt.app.openExternal(RECOMMENDED_APP_URL)}
          >
            Get Kip Agent
          </button>
        </div>
      )}

      {apps === null ? (
        !engineDown && <p className="text-sm text-krypt-dim">Checking...</p>
      ) : nothing ? (
        <p className="text-sm text-krypt-muted">No AI app that can connect was found here.</p>
      ) : (
        <div>
          <ul className="krypt-flat divide-y divide-krypt-border">
            {rows.map((a: AiAppState) => (
              <AppRow
                key={a.id} app={a} busy={busy === a.id} disabled={off} act={act}
                late={a.addedAt !== null && now - a.addedAt > LATE_MS}
                bright={a.id === ready[0]?.id} onPick={() => void pick([a.id])}
              />
            ))}
          </ul>
          <div className="mt-2 flex items-center gap-3">
            {here.length > SHOWN && (
              <button type="button" className="text-xs text-krypt-muted hover:text-white" onClick={() => setAll(!all)}>
                {all ? 'Show fewer' : `Show ${here.length - SHOWN} more`}
              </button>
            )}
            {open && ready.length > 1 && (
              <button
                type="button" className="krypt-btn-ghost ml-auto text-xs" disabled={off}
                onClick={() => void pick(
                  ready.map((a) => a.id),
                  `Connect ${ready.map((a) => aiAppName(a.id)).join(', ')}? Each gets one entry in its settings, and a backup of the old file is kept.`,
                )}
              >
                Connect all {ready.length}
              </button>
            )}
          </div>
        </div>
      )}

      {onAutopilot && (
        <div className="krypt-flat flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3">
          <div className="min-w-[14rem] flex-1">
            <div className="text-sm text-white">No AI app?</div>
            <p className="text-xs leading-relaxed text-krypt-dim">
              Krypt Trader can run one for you. You need a key from Google, which is free to start.
            </p>
          </div>
          <GlassButton
            variant={nothing ? 'primary' : 'default'} className="px-4 py-1.5 text-xs" disabled={engineDown}
            data-testid="connect-autopilot-setup" onClick={onAutopilot}
          >
            Set up Autopilot
          </GlassButton>
        </div>
      )}

      <details className="text-xs text-krypt-muted">
        <summary className="cursor-pointer select-none hover:text-white">Any other AI app</summary>
        <p className="mt-2 leading-relaxed text-krypt-dim">
          If it supports MCP, copy the config and paste it into its MCP settings, then restart it. If it asks for a type, choose Streamable HTTP.
        </p>
        <div className="mt-2 flex flex-wrap gap-1">
          <button type="button" className="krypt-btn-default text-xs" disabled={engineDown} onClick={() => void api.copy('other')}>
            <Copy className="h-3.5 w-3.5" /> Copy config
          </button>
          <button type="button" className="krypt-btn-ghost text-xs" disabled={engineDown} onClick={() => void api.copy('other-form')}>
            For apps with a form (address and token)
          </button>
          <button type="button" className="krypt-btn-ghost text-xs" disabled={engineDown} onClick={() => void api.copy('other-stdio')}>
            For apps that only start programs (stdio)
          </button>
        </div>
        <p className="mt-4 leading-relaxed text-krypt-dim">
          ChatGPT, Claude and Gemini in a web browser cannot connect. For those, copy the guide and paste it into the chat.
        </p>
        <div className="mt-2 flex flex-wrap gap-1">
          <button type="button" className="krypt-btn-default text-xs" onClick={() => void api.guide('clipboard')}>
            <Copy className="h-3.5 w-3.5" /> Copy the guide
          </button>
          <button type="button" className="krypt-btn-ghost text-xs" onClick={() => void api.guide('file')}>
            <FileDown className="h-3.5 w-3.5" /> Save as a file
          </button>
        </div>
      </details>
    </div>
  );
}
