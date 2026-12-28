import { useState } from 'react';
import { AlertTriangle, Bot, CheckCircle2, RotateCcw, XCircle } from 'lucide-react';
import type { TraderConfig } from '@shared/types';
import type { McpStatus } from '@shared/market';
import type { PageId } from '../../App';
import { Card, ConfirmDialog, NumberInput, Section, Switch } from '../common';
import { ConnectionsPanel } from '../ConnectionsPanel';
import { HttpApiCard } from '../HttpApiCard';
import { AppRow, LATE_MS } from '../connect/AppRow';
import type { AiAppsApi } from '../connect/useAiApps';
import { useToast } from '../../state/ToastProvider';
import { cls, fmtNum, fmtTimeShort } from '../../utils/format';
import { userMessage } from '../../utils/errors';

/** Connection: the connected apps and the technical side of the link to them. */
export function ConnectionPanel({ config, status: s, error, api, patch, onNav, onChanged }: {
  config: TraderConfig | null;
  status: McpStatus | null;
  error: string | null;
  api: AiAppsApi;
  patch: (p: Partial<TraderConfig>) => Promise<void>;
  onNav?: (p: PageId) => void;
  onChanged: () => void;
}) {
  const toast = useToast();
  const [confirmRotate, setConfirmRotate] = useState(false);
  const connected = (api.apps ?? []).filter((a) => a.entry !== 'none' || a.seenAt !== null);
  return (
    <>
      {connected.length > 0 && (
        <Section title="Connected apps" description="The AI apps that have Krypt Trader in their settings.">
          <ul className="krypt-flat divide-y divide-krypt-border">
            {connected.map((x) => (
              <AppRow
                key={x.id} app={x} busy={api.busy === x.id} disabled={api.engineDown || api.busy !== null} act={api.act}
                late={x.addedAt !== null && api.now - x.addedAt > LATE_MS}
              />
            ))}
          </ul>
        </Section>
      )}

      <Section title="Connection" description="A loopback MCP server inside the app. Nothing outside this computer can reach it.">
        <Card>
          <ServerRow status={s} error={error} />
          <div className="mt-4 grid gap-3 md:grid-cols-2">
            <Switch
              checked={!!config?.mcpEnabled}
              onChange={(v) => void patch({ mcpEnabled: v })}
              label="Enable the MCP server"
              description="Off by default. Switching it off closes the port immediately."
            />
            <div>
              <span className="krypt-label">Port</span>
              <NumberInput
                value={config?.mcpPort ?? 47821}
                min={1024}
                max={65535}
                onChange={(v) => void patch({ mcpPort: Math.round(v) })}
              />
              <span className="krypt-hint">
                Change it only if another program already uses this port. Then press Repair on each connected app.
              </span>
            </div>
          </div>
          <div className="mt-4 flex flex-wrap items-center gap-3 text-xs text-krypt-muted">
            <span>
              Default agent&apos;s token: {s?.hasToken ? 'set (encrypted)' : 'created on first enable'}.
              {' '}Each of your agents has its own (Connect on its card).
            </span>
            {s?.hasToken && (
              <button onClick={() => setConfirmRotate(true)} className="krypt-btn-ghost text-xs">
                <RotateCcw className="h-3.5 w-3.5" /> Rotate Default&apos;s token
              </button>
            )}
            <span className="ml-auto">
              {s?.clients.length ? `Seen: ${s.clients.join(', ')}` : 'No client has connected yet.'}
              {s?.lastCallAt && ` · last call ${fmtTimeShort(s.lastCallAt)} (${s.lastTool})`}
            </span>
          </div>
        </Card>
      </Section>

      <ConnectionsPanel onNav={onNav} />

      {/* The door for everything that does not speak MCP. */}
      <div className="mb-6">
        <HttpApiCard config={config} status={s} patch={patch} />
      </div>
      <ConfirmDialog
        open={confirmRotate}
        title="Rotate the Default agent's token?"
        confirmLabel="Rotate"
        onClose={() => setConfirmRotate(false)}
        onConfirm={() => {
          setConfirmRotate(false);
          window.krypt.terminal.mcpRotateToken({ agentId: 'default' }).then(() => {
            toast.success('New token. Press Repair on each app you connected.');
            onChanged();
            void api.reload();
          }, (e) => toast.error(userMessage(e)));
        }}
        body={<p>Every app connected as the Default agent is turned away until you press Repair on it and restart it. Your other agents keep their own tokens. Do this if one of those files may have leaked.</p>}
      />
    </>
  );
}

function ServerRow({ status, error }: { status: McpStatus | null; error: string | null }) {
  const running = !!status?.running;
  const enabled = !!status?.enabled;
  const Icon = running ? CheckCircle2 : status?.lastError ? AlertTriangle : XCircle;
  const tone = running ? 'text-krypt-win' : status?.lastError ? 'text-krypt-warn' : 'text-krypt-dim';
  return (
    <div>
      <div className="flex items-center gap-2">
        <Icon className={cls('h-4 w-4', tone)} />
        <Bot className="h-4 w-4 text-krypt-muted" />
        <span className="text-sm text-white">MCP server</span>
        <span className={cls('text-xs', tone)}>
          {running ? `listening on 127.0.0.1:${status?.port}` : enabled ? 'not listening' : 'off'}
        </span>
        {status && running && (
          <span className="ml-auto font-mono text-xs text-krypt-dim">
            {fmtNum(status.calls)} tool call{status.calls === 1 ? '' : 's'} this session
          </span>
        )}
      </div>
      {(status?.lastError || error) && (
        <div className="mt-1 flex gap-1.5 text-xs leading-relaxed text-krypt-warn">
          <AlertTriangle className="mt-px h-3 w-3 shrink-0" />
          <span>{status?.lastError ?? error}</span>
        </div>
      )}
    </div>
  );
}
