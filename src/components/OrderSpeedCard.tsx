import { useEffect, useState } from 'react';
import { Timer } from 'lucide-react';
import type { OrderSpeed } from '@shared/types';
import { userMessage } from '../utils/errors';
import { Card, ConfirmDialog } from './common';

/** Times real orders so a backtest can use this user's own delay. The test
 * spends nothing but it does send real orders, so it always asks first. */
export function OrderSpeedCard({ live }: { live: boolean }) {
  const [speed, setSpeed] = useState<OrderSpeed | null>(null);
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    let gone = false;
    window.krypt.trading.orderSpeed()
      .then((r) => { if (!gone) setSpeed(r?.latency ?? null); })
      .catch(() => { /* engine down: stays a dash */ });
    return () => { gone = true; };
  }, []);

  const test = async () => {
    setAsking(false);
    setBusy(true);
    setNote(null);
    try {
      const r = await window.krypt.trading.testOrderSpeed();
      if (r) setSpeed(r.latency);
      setNote(r ? { ok: r.ok, text: r.message } : { ok: false, text: 'The engine is not running.' });
    } catch (e) {
      setNote({ ok: false, text: userMessage(e) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card className="mt-4" header={<div className="text-xs text-krypt-muted">Your order speed</div>}>
      <div className="flex flex-wrap items-center gap-x-6 gap-y-3">
        <div>
          <div className="font-mono text-lg text-white">{speed ? `${speed.delayMs} ms` : '—'}</div>
          <div className="text-xs text-krypt-dim">
            {!speed ? 'Not measured yet'
              : speed.exact ? 'from a price change to your order reaching Kalshi'
                : 'for an order to reach Kalshi and be answered'}
          </div>
        </div>
        <p className="max-w-md flex-1 text-xs leading-relaxed text-krypt-dim">
          Backtests delay every order by this much, so results match your own connection. It applies to
          markets recorded with detailed prices. Real orders keep it up to date.
        </p>
        <button
          onClick={() => setAsking(true)}
          disabled={!live || busy}
          title={live ? undefined : 'Paper never sends orders to Kalshi'}
          className="inline-flex items-center gap-2 rounded-md border border-krypt-border bg-krypt-surface2 px-3 py-1.5 text-xs text-white transition-colors hover:border-krypt-accent/50 disabled:opacity-50"
        >
          <Timer className="h-3.5 w-3.5" />
          {busy ? 'Testing…' : 'Test my speed'}
        </button>
      </div>
      {!live && <p className="mt-2 text-xs text-krypt-dim">Testing needs Live, because Paper never sends orders to Kalshi.</p>}
      {note && (
        <p role="status" className={`mt-2 text-xs ${note.ok ? 'text-krypt-win' : 'text-krypt-warn'}`}>{note.text}</p>
      )}
      <ConfirmDialog
        open={asking}
        title="Send 5 test orders to Kalshi?"
        body={(
          <>
            This places five real orders on your account, one at a time: 1 contract at 1¢, in a
            15-minute crypto market near 50¢. Each one is cancelled right away. They should not fill. If one ever
            did, it would cost about 1¢.
          </>
        )}
        confirmLabel="Send test orders"
        onConfirm={() => void test()}
        onClose={() => setAsking(false)}
      />
    </Card>
  );
}
