import { useEffect, useRef, useState } from 'react';
import { Check, Copy } from 'lucide-react';
import { aiAppName, type AiAppId } from '@shared/aiApps';
import type { AgentLine } from '../../utils/agentNext';
import { firstMessage } from '../../utils/firstMessage';
import { cls } from '../../utils/format';
import { useToast } from '../../state/ToastProvider';
import { GlassButton } from '../glass/GlassButton';
import { AFTER_CONNECT } from './afterConnect';
import { LATE_MS } from './AppRow';

/**
 * After Connect: restart the app, paste one message. The two things people did
 * not know they had to do, and the reason "I connected it and nothing happened".
 * The message is copied only when the button is pressed: a silent copy would
 * throw away what the user had on the clipboard.
 */
export function PasteCard({ app, seen, addedAt, live, canPractise, serverName, line, onAddAgain, onUseAnother }: {
  app: AiAppId;
  /** The app has connected since it was added. */
  seen: boolean;
  addedAt: number | null;
  /** Agent trading is LIVE. */
  live: boolean;
  /** This agent may place practice orders. */
  canPractise: boolean;
  /** The name this agent has inside an AI app. */
  serverName?: string;
  /** What it is doing right now, once it calls something. */
  line?: AgentLine | null;
  onAddAgain: () => void;
  onUseAnother: () => void;
}) {
  const toast = useToast();
  const name = aiAppName(app);
  const message = firstMessage(canPractise, serverName);
  const [copied, setCopied] = useState(false);
  const [late, setLate] = useState(false);
  const timer = useRef(0);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  useEffect(() => {
    setLate(false);
    if (seen || addedAt === null) return undefined;
    const t = window.setTimeout(() => setLate(true), Math.max(0, addedAt + LATE_MS - Date.now()));
    return () => window.clearTimeout(t);
  }, [seen, addedAt]);

  const copy = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(message);
      setCopied(true);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(false), 2_000);
    } catch {
      toast.error('Could not reach the clipboard. Select the message and copy it by hand.');
    }
  };

  return (
    <div className="space-y-3" data-testid="paste-card">
      <h3 className="text-base font-semibold text-white">
        {seen ? <>Give {name} its first job</> : <>Two things to do in {name}</>}
      </h3>
      {seen ? (
        <p className="text-sm text-white/90">Paste this message into a new chat.</p>
      ) : (
        <ol className="list-decimal space-y-1.5 pl-5 text-sm text-white/90">
          <li>{AFTER_CONNECT[app].text}</li>
          <li>Paste this message into a new chat.</li>
        </ol>
      )}
      <pre className="krypt-flat max-h-[4.75rem] select-text overflow-y-auto whitespace-pre-wrap p-3 font-sans text-xs leading-relaxed text-krypt-muted">
        {message}
      </pre>
      <div className="flex flex-wrap items-center gap-3">
        <GlassButton variant="primary" onClick={() => void copy()} data-testid="copy-first-message">
          {copied ? <><Check className="h-4 w-4" /> Copied</> : <><Copy className="h-4 w-4" /> Copy the message</>}
        </GlassButton>
        <p role="status" className={cls('text-sm', seen || line ? 'text-krypt-win' : 'text-krypt-muted')}>
          {line ? <span title={line.title}>{line.text}</span>
            : seen ? <>{name} is connected. Now paste the message.</> : <>Waiting for {name}...</>}
        </p>
      </div>
      <p className={cls('text-xs', live ? 'text-krypt-loss' : 'text-krypt-dim')}>
        {live
          ? 'Agent trading is LIVE. This message only asks for forecasts, not orders.'
          : <>If {name} asks to use krypt-trader, press Allow.</>}
      </p>
      {late && !seen && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-krypt-warn" data-testid="connect-late">
          <span className="min-w-[14rem] flex-1">
            Still waiting? Keep Krypt Trader open. Close {name} fully, open it again, then paste the message.
          </span>
          <button type="button" className="krypt-btn-ghost text-xs" onClick={onAddAgain}>Add it again</button>
        </div>
      )}
      <button type="button" className="text-xs text-krypt-muted hover:text-white" onClick={onUseAnother}>
        Use another AI
      </button>
    </div>
  );
}
