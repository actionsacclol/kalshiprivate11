import { useState } from 'react';
import type { ReactNode } from 'react';
import { CheckCircle2, Copy, FolderOpen, MoreHorizontal, Trash2 } from 'lucide-react';
import { aiAppName, RECOMMENDED_APP, type AiAppId, type AiAppState } from '@shared/aiApps';
import { cls, fmtDateTime } from '../../utils/format';
import { GlassButton } from '../glass/GlassButton';
import { AFTER_CONNECT } from './afterConnect';
import { RecommendedChip, RecommendedWhy } from './Recommended';

export interface AppActions {
  connect: (id: AiAppId) => void;
  remove: (id: AiAppId) => void;
  copy: (id: AiAppId) => void;
  openFolder: (id: AiAppId) => void;
}

/** After this long without a connection, the row says what usually fixes it. */
export const LATE_MS = 180_000;

/** One AI app: what state its connection is in, in words, and the one thing to do next.
 *  In a pick list (`onPick`) an app that is not connected is a name and a button. */
export function AppRow({ app, busy, late, disabled, act, onPick, bright }: {
  onPick?: () => void;
  /** The one bright button of its screen. */
  bright?: boolean;
  app: AiAppState;
  /** Being written right now. */
  busy: boolean;
  /** Connected a while ago and still silent. */
  late: boolean;
  disabled: boolean;
  act: AppActions;
}) {
  const [more, setMore] = useState(false);
  const name = aiAppName(app.id);
  const connected = app.seenAt !== null && app.entry !== 'stale';
  const waiting = app.entry === 'current' && !connected;

  const plain = !!onPick && app.entry === 'none' && !connected;
  const recommended = app.id === RECOMMENDED_APP;

  let line: ReactNode = 'Ready to connect.';
  if (busy) line = 'Adding…';
  else if (app.entry === 'stale') line = 'Out of date: the port, the token or the name changed.';
  else if (connected) line = <>Connected. Last seen {fmtDateTime(new Date(app.seenAt!).toISOString())}.</>;
  else if (waiting) {
    line = (
      <>
        Added. Now: {AFTER_CONNECT[app.id].text}
        {late && (
          <span className="mt-0.5 block text-krypt-warn" data-testid="connect-late">
            Still nothing? Keep Krypt Trader open, restart {name} once more, then ask it to use krypt-trader.
          </span>
        )}
      </>
    );
  }

  return (
    <li className="px-4 py-3" data-testid={`ai-app-${app.id}`}>
      <div className="flex items-center gap-3">
        {!plain && (
          <span className="grid h-5 w-5 shrink-0 place-items-center">
            {connected
              ? <CheckCircle2 className="h-4 w-4 text-krypt-win" />
              : <span className={cls('h-2 w-2 rounded-full', app.entry === 'none' ? 'bg-krypt-dim' : 'bg-krypt-warn')} />}
          </span>
        )}
        <div className="min-w-0 flex-1" role="status">
          <div className="text-sm text-white">{name}{recommended && <RecommendedChip />}</div>
          {recommended && plain && !busy && (
            <div className="text-xs leading-relaxed text-krypt-dim" data-testid="connect-recommended-why"><RecommendedWhy /></div>
          )}
          {(!plain || busy) && (
            <div className={cls('text-xs leading-relaxed', app.entry === 'stale' ? 'text-krypt-warn' : 'text-krypt-dim')}>{line}</div>
          )}
        </div>
        {app.entry === 'none' && !connected && (
          <GlassButton
            variant={bright ? 'primary' : 'default'} disabled={disabled || busy} className="px-4 py-1.5 text-xs"
            onClick={() => (onPick ? onPick() : act.connect(app.id))}
          >
            Connect
          </GlassButton>
        )}
        {waiting && late && (
          <button type="button" className="krypt-btn-default text-xs" disabled={disabled || busy} onClick={() => act.connect(app.id)}>
            Add it again
          </button>
        )}
        {app.entry === 'stale' && (
          <button type="button" className="krypt-btn-default text-xs" disabled={disabled || busy} onClick={() => act.connect(app.id)}>
            Repair
          </button>
        )}
        {!plain && (
          <button
            type="button" className="rounded-md p-1.5 text-krypt-dim hover:text-white" aria-label="More" aria-expanded={more}
            onClick={() => setMore(!more)}
          >
            <MoreHorizontal className="h-4 w-4" />
          </button>
        )}
      </div>
      {more && (
        <div className="mt-2 flex flex-wrap gap-1 pl-8">
          {app.entry !== 'none' && (
            <button type="button" className="krypt-btn-ghost text-xs" disabled={disabled || busy} onClick={() => act.remove(app.id)}>
              <Trash2 className="h-3.5 w-3.5" /> Remove
            </button>
          )}
          <button type="button" className="krypt-btn-ghost text-xs" disabled={disabled} onClick={() => act.copy(app.id)}>
            <Copy className="h-3.5 w-3.5" /> Copy config
          </button>
          <button type="button" className="krypt-btn-ghost text-xs" onClick={() => act.openFolder(app.id)}>
            <FolderOpen className="h-3.5 w-3.5" /> Open its settings folder
          </button>
        </div>
      )}
    </li>
  );
}
