import React, { useCallback, useEffect, useState } from 'react';
import { KeyRound, Loader2, Radio, ShieldCheck } from 'lucide-react';
import type { PaperStatus } from '@shared/types';
import { Modal } from './common';
import { KalshiKeyWizard } from './KalshiKeyWizard';
import { useApp } from '../state/AppStateProvider';
import { useToast } from '../state/ToastProvider';
import { isLive } from '../utils/account';
import { userMessage } from '../utils/errors';

/**
 * "Live Kalshi data in Paper": the one switch that lets a Paper account use
 * Kalshi's live data connection (the real settlement index, the live order
 * book, every trade) with the user's saved key.
 *
 * What it must make plain, in this order: what you get, and that it cannot
 * order anything. The backend signs the OPENING of the data connection and
 * nothing else (kalshi_auth.sign_data_feed_handshake); every request stays
 * refused in Paper. So the words here never say "connect your account" or
 * "sign in": the account is not what is being used.
 *
 * Shown only in Paper. Three states, one bright button at most:
 *   no key   -> what Paper is missing, and "Add a Kalshi key" (the wizard;
 *               finishing it switches live data on, which is why it was opened)
 *   key, off -> "Turn on live data"
 *   on       -> one quiet line that says whether it is connected
 */
export function PaperLiveData({ className }: { className?: string }) {
  const { config, credentialsAll, refresh } = useApp();
  const toast = useToast();
  const [live, setLive] = useState<PaperStatus['liveData'] | null>(null);
  const [busy, setBusy] = useState(false);
  const [wizard, setWizard] = useState(false);
  const [since, setSince] = useState<number | null>(null);
  const paper = !!config && !isLive(config);
  const on = config?.paperLiveData === true;

  const load = useCallback(async (): Promise<void> => {
    try {
      setLive((await window.krypt.paper.status())?.liveData ?? null);
    } catch {
      setLive(null);
    }
  }, []);

  // A local read (no network). Often only while the connection is coming up.
  useEffect(() => {
    if (!paper) return undefined;
    void load();
    const t = window.setInterval(() => { void load(); }, on && !live?.connected ? 2000 : 10000);
    return () => window.clearInterval(t);
  }, [paper, on, live?.connected, load]);

  // "Connecting" is only believable for a while.
  useEffect(() => {
    setSince(on && !live?.connected ? Date.now() : null);
  }, [on, live?.connected]);
  const [, tick] = useState(0);
  useEffect(() => {
    if (since === null) return undefined;
    const t = window.setTimeout(() => tick((n) => n + 1), 21000);
    return () => window.clearTimeout(t);
  }, [since]);

  const set = async (value: boolean): Promise<void> => {
    setBusy(true);
    try {
      await window.krypt.config.update({ paperLiveData: value });
      await refresh.state();
      void load();
    } catch (e) {
      toast.error(userMessage(e));
    } finally {
      setBusy(false);
    }
  };

  if (!paper || live?.available === false) return null;

  const hasKey = !!(credentialsAll?.production?.hasApiKey && credentialsAll?.production?.hasRsaKey);
  const wrap = `rounded-lg border px-3 py-2.5 text-xs ${className ?? ''}`;

  if (on && hasKey) {
    const slow = since !== null && Date.now() - since > 20000;
    return (
      <div
        className={`${wrap} flex flex-wrap items-center gap-x-3 gap-y-1 border-krypt-border bg-krypt-surface2 text-krypt-dim`}
        data-testid="paper-live-data" data-state={live?.connected ? 'connected' : 'connecting'}
      >
        {live?.connected ? (
          <>
            <Radio className="h-3.5 w-3.5 shrink-0 text-krypt-win" />
            <span>
              <span className="font-semibold text-white">Live Kalshi data is on.</span>{' '}
              {live.index
                ? 'Prices, the order book and the index these markets settle on come from Kalshi’s live feed.'
                : 'Prices and the order book come from Kalshi’s live feed.'}{' '}
              Paper still cannot send an order to Kalshi.
            </span>
          </>
        ) : (
          <>
            <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-krypt-accent" />
            <span>
              <span className="font-semibold text-white">Live Kalshi data is on.</span>{' '}
              {slow
                ? 'Not connected yet. It keeps trying by itself. It needs a saved key that Kalshi accepts (API Keys has a test), and a network that allows the connection.'
                : 'Connecting to Kalshi…'}
            </span>
          </>
        )}
        <button
          type="button" disabled={busy} onClick={() => void set(false)}
          className="ml-auto text-krypt-muted underline-offset-2 hover:text-white hover:underline"
          data-testid="paper-live-data-off"
        >
          Turn off
        </button>
      </div>
    );
  }

  return (
    <>
      <div
        className={`${wrap} border-krypt-accent/40 bg-krypt-accent/5`}
        data-testid="paper-live-data" data-state={hasKey ? 'off' : 'no-key'}
      >
        <div className="flex flex-wrap items-start gap-3">
          <Radio className="mt-0.5 h-4 w-4 shrink-0 text-krypt-accent" />
          <div className="min-w-0 flex-1 space-y-1">
            <div className="text-sm font-semibold text-white">Get Kalshi’s live data in Paper</div>
            <p className="text-krypt-dim">
              {hasKey
                ? 'Paper is reading Kalshi’s public pages. Switch this on and it gets what a Live account gets: the index these markets settle on every second, the live order book and every trade. Paper fills, recordings and backtests get closer to the real thing.'
                : 'Paper is reading Kalshi’s public pages. With a Kalshi key it gets what a Live account gets: the index these markets settle on every second, the live order book and every trade. Paper fills, recordings and backtests get closer to the real thing. The key is free and you need no money on Kalshi.'}
            </p>
            <p className="flex items-start gap-1.5 text-krypt-muted">
              <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-krypt-win" />
              <span>
                Your key is used for one thing: opening Kalshi’s data connection. No order can be sent over it, and Paper still cannot place, change or cancel anything on your real account.
              </span>
            </p>
            <p className="text-krypt-muted" data-testid="paper-live-data-use">
              It downloads about 0.3 GB an hour while the app is open, so leave it off on a connection with a data limit.
            </p>
          </div>
          {hasKey ? (
            <button
              type="button" disabled={busy} onClick={() => void set(true)}
              className="krypt-btn-primary shrink-0" data-testid="paper-live-data-on"
            >
              {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Radio className="h-4 w-4" />}
              Turn on live data
            </button>
          ) : (
            <button
              type="button" onClick={() => setWizard(true)}
              className="krypt-btn-primary shrink-0" data-testid="paper-live-data-addkey"
            >
              <KeyRound className="h-4 w-4" /> Add a Kalshi key
            </button>
          )}
        </div>
      </div>
      <Modal open={wizard} onClose={() => setWizard(false)}>
        <KalshiKeyWizard
          onDone={(v) => {
            setWizard(false);
            void refresh.credentials();
            // Done only appears after Kalshi accepted the key, and this card
            // is why the wizard was opened.
            if (v) void set(true);
          }}
          onSkip={() => setWizard(false)}
          onBackOut={() => setWizard(false)}
        />
      </Modal>
    </>
  );
}
