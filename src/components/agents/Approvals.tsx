import { useRef, useState } from 'react';
import type { McpOrderRow } from '@shared/market';
import { publishActivity } from '../../state/activity';
import { useToast } from '../../state/ToastProvider';
import { userMessage } from '../../utils/errors';
import { cls, fmtCents, fmtTimeShort, fmtUsd } from '../../utils/format';
import { Card } from '../common';

const envLabel = (e?: string | null): string => (
  e === 'production' ? 'Live' : e === 'paper' ? 'Paper' : e === 'demo' ? 'retired demo' : 'unknown');

/**
 * Real orders an agent wants to place, each waiting for a yes or a no. The
 * engine checks an approved order again before it sends it; what this list owes
 * the user is every fact about the order, and one decision per press.
 */
export function Approvals({ pending, env, onDone }: {
  pending: McpOrderRow[];
  /** The ledger the app trades in now: 'paper' or 'production' (Live). */
  env: string;
  /** Read the list again. Called after every answer, taken or not. */
  onDone: () => void;
}) {
  const toast = useToast();
  // Orders being answered, by id: one shared "deciding" id was cleared by a
  // second answer and gave the first order its buttons back mid-send.
  const [sending, setSending] = useState<number[]>([]);
  // Answered, but still listed until the next read.
  const [answered, setAnswered] = useState<number[]>([]);
  const locked = useRef(new Set<number>());

  const decide = async (id: number, approve: boolean): Promise<void> => {
    if (locked.current.has(id)) return;
    locked.current.add(id);
    setSending((l) => [...l, id]);
    try {
      const res = await window.krypt.terminal.mcpDecide({ id, approve });
      // Only an answer that took is a decision; a refused one (expired,
      // re-vet failed) is just the backend's message.
      publishActivity(() => (res.ok
        ? { kind: 'agent', mode: 'live', message: res.message, approvalId: id, decision: approve ? 'approved' : 'rejected' }
        : { kind: 'agent', mode: 'action', message: res.message, approvalId: null, decision: null }));
      if (res.ok) {
        setAnswered((l) => [...l, id]);
        toast.success(res.message);
      } else {
        locked.current.delete(id);
        toast.warn(res.message);
      }
    } catch (e) {
      locked.current.delete(id);
      toast.error(userMessage(e));
    } finally {
      setSending((l) => l.filter((x) => x !== id));
      onDone();
    }
  };

  if (pending.length === 0) return null;
  return (
    <div data-qa="approvals">
      <Card className="mb-4 ring-1 ring-krypt-warn/40">
        <div className="mb-1 text-sm font-medium text-white">Real orders waiting for your OK ({pending.length})</div>
        <p className="mb-3 text-xs text-krypt-muted">
          Each one expires after 10 minutes. Price, limits and today&apos;s loss are checked again before it is sent.
        </p>
        <div className="space-y-2">
          {pending.map((o) => {
            // Paper trades production's tickers, so without the account mode a
            // practice order and a real-money one read identically. One made in
            // another mode than the app is in now cannot be approved (the
            // backend refuses it too), only rejected.
            const otherEnv = !!o.env && o.env !== env;
            const done = sending.includes(o.id) || answered.includes(o.id);
            return (
              <div
                key={o.id}
                className="flex flex-wrap items-center gap-3 rounded-lg border border-krypt-border bg-krypt-surface2 px-3 py-2"
                data-qa={`approval-${o.id}`}
              >
                <span className="font-mono text-xs text-krypt-dim">#{o.id}</span>
                <span
                  className={cls(
                    'rounded px-1.5 py-0.5 text-xs',
                    o.env === 'production' ? 'bg-krypt-loss/15 text-krypt-loss' : 'bg-krypt-surface text-krypt-muted',
                  )}
                  title={o.env === 'production' ? 'Real money' : o.env === 'paper' ? 'Practice money' : undefined}
                >
                  {envLabel(o.env)}
                </span>
                <span className="font-mono text-xs text-white">
                  {o.action.toUpperCase()} {o.count} {o.side.toUpperCase()} {o.ticker} @ {fmtCents(o.priceCents)}
                </span>
                <span className="text-xs text-krypt-muted">
                  {fmtUsd(o.committedUsd)} · <span className="text-white">{o.agentName ?? 'deleted agent'}</span>
                  {o.client ? ` via ${o.client}` : ''} · {fmtTimeShort(o.at)}
                </span>
                {otherEnv && (
                  <span className="text-xs text-krypt-warn">
                    Made in {envLabel(o.env)}, but the app is now in {envLabel(env)}. You can only reject it.
                  </span>
                )}
                <div className="ml-auto flex gap-2">
                  <button
                    type="button"
                    onClick={() => void decide(o.id, false)}
                    disabled={done}
                    className="krypt-btn-default text-xs"
                    data-qa={`reject-${o.id}`}
                  >
                    Reject
                  </button>
                  <button
                    type="button"
                    onClick={() => void decide(o.id, true)}
                    disabled={done || sending.length > 0 || otherEnv}
                    className="krypt-btn-danger text-xs"
                    data-qa={`approve-${o.id}`}
                  >
                    Approve &amp; send ({envLabel(o.env || env)})
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      </Card>
    </div>
  );
}
