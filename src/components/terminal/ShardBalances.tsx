import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertTriangle, ArrowLeftRight, ArrowRight, ExternalLink, Wallet,
} from 'lucide-react';
import { ConfirmDialog, NumberInput } from '../common';
import { useToast } from '../../state/ToastProvider';
import { useApp } from '../../state/AppStateProvider';
import { cls } from '../../utils/format';
import { userMessage } from '../../utils/errors';

/**
 * Where your collateral actually sits, and a way to move it.
 *
 * Kalshi splits trading across matching engines and allocates collateral PER
 * SHARD, with no auto-rebalancing for retail accounts. So "I have $2,000" is
 * not one number — an order can only be filled on a shard your money is on,
 * and a rejection for insufficient collateral does not say which shard it
 * meant. Showing the split permanently, rather than only when one hits zero,
 * is the difference between a user diagnosing that in a glance and filing a
 * support report.
 *
 * The transfer moves REAL money, so it is fenced the same way the order
 * ticket is: the amount is typed rather than inferred, a confirmation names
 * the exact figure and both engines, the button is disabled in flight because
 * the endpoint takes no idempotency key, and every rail is re-enforced in the
 * backend regardless of what this sends.
 *
 * Two surfaces render it, and they share ONE implementation of the money path
 * (`useShardTransfer` + `TransferControls` + `TransferConfirm`):
 *
 *   ShardBalances — the full card, on My Book and the 15m crypto page.
 *   ShardStrip    — the compact always-on-screen strip in the top bar, so
 *                   "which exchange can this order even fill on, and can I
 *                   fix it right now" is answerable without leaving the page
 *                   you are trading from.
 *
 * A second copy of the submit call would be a second place for a rail to go
 * missing, which is exactly the divergence-from-our-own-pattern shape the v6
 * audit kept finding.
 */
export interface ShardCash {
  index: number;
  name: string;
  cashUsd: number;
}

/** Shared transfer state. Every hook here runs unconditionally, so a caller
 *  may bail out on `sorted.length < 2` AFTER calling this — never before. */
function useShardTransfer(shards: ShardCash[], onDone?: () => void) {
  const toast = useToast();
  const sorted = useMemo(
    () => [...shards].sort((a, b) => a.index - b.index), [shards]);

  const richest = useMemo(
    () => [...sorted].sort((a, b) => b.cashUsd - a.cashUsd)[0], [sorted]);
  const poorest = useMemo(
    () => [...sorted].sort((a, b) => a.cashUsd - b.cashUsd)[0], [sorted]);

  const [from, setFrom] = useState<number | null>(null);
  const [to, setTo] = useState<number | null>(null);
  const [amount, setAmount] = useState('');
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);

  const src = sorted.find((s) => s.index === (from ?? richest?.index));
  const dst = sorted.find((s) => s.index === (to ?? poorest?.index));
  const parsed = Number(amount);
  const available = src?.cashUsd ?? 0;
  const valid = !!src && !!dst && src.index !== dst.index
    && Number.isFinite(parsed) && parsed > 0 && parsed <= available;

  async function run(): Promise<void> {
    if (!src || !dst) return;
    setConfirming(false);
    setBusy(true);
    try {
      const res = await window.krypt.terminal.shardTransfer({
        amountUsd: parsed, fromShard: src.index, toShard: dst.index,
      });
      if (res.ok) {
        toast.success(res.message);
        setAmount('');
      } else {
        toast.error(res.message);
      }
      onDone?.();
    } catch (e) {
      toast.error(userMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return {
    sorted, src, dst, parsed, available, valid, busy,
    amount, setAmount, setFrom, setTo,
    confirming, setConfirming, run,
  };
}

type Transfer = ReturnType<typeof useShardTransfer>;

/** The amount/from/to row. Identical on both surfaces on purpose. */
function TransferControls({ t, transferUrl }: { t: Transfer; transferUrl: string }) {
  const { sorted, src, dst, parsed, available, valid, busy } = t;
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <span className="text-xs text-krypt-muted">Move</span>
      <span className="flex items-center rounded border border-krypt-border bg-krypt-surface2 px-1.5">
        <span className="text-xs opacity-70">$</span>
        <input
          value={t.amount}
          onChange={(e) => t.setAmount(e.target.value)}
          inputMode="decimal"
          placeholder="0.00"
          aria-label="Amount to move"
          className="w-20 bg-transparent px-1 py-0.5 text-xs outline-none"
        />
      </span>

      <select
        value={src?.index ?? ''}
        onChange={(e) => t.setFrom(Number(e.target.value))}
        aria-label="Move from"
        className="rounded border border-krypt-border bg-krypt-surface2 px-1.5 py-0.5 text-xs"
      >
        {sorted.map((s) => (
          <option key={s.index} value={s.index}>
            {s.name} (${s.cashUsd.toFixed(2)})
          </option>
        ))}
      </select>

      <ArrowRight className="h-3 w-3 text-krypt-dim" />

      <select
        value={dst?.index ?? ''}
        onChange={(e) => t.setTo(Number(e.target.value))}
        aria-label="Move to"
        className="rounded border border-krypt-border bg-krypt-surface2 px-1.5 py-0.5 text-xs"
      >
        {sorted.map((s) => (
          <option key={s.index} value={s.index}>{s.name}</option>
        ))}
      </select>

      <button
        disabled={!valid || busy}
        onClick={() => t.setConfirming(true)}
        className="rounded border border-krypt-border px-2 py-0.5 text-xs font-medium hover:bg-krypt-surface2 disabled:cursor-not-allowed disabled:opacity-40"
      >
        {busy ? 'Moving…' : 'Move'}
      </button>

      {/* Only when we actually have a destination. A button that opens nothing
          is worse than an absent one — it reads as "Kalshi is down". */}
      {!!transferUrl && (
        <button
          onClick={() => void window.krypt.app.openExternal(transferUrl)}
          className="inline-flex items-center gap-1 rounded border border-krypt-border px-2 py-0.5 text-xs hover:bg-krypt-surface2"
          title="Do it on Kalshi instead"
        >
          On Kalshi
          <ExternalLink className="h-3 w-3" />
        </button>
      )}

      {src && dst && src.index === dst.index && (
        <span className="text-xs text-krypt-muted">
          Pick two different exchanges.
        </span>
      )}
      {Number.isFinite(parsed) && parsed > available && (
        <span className="text-xs text-krypt-muted">
          {src?.name} only holds ${available.toFixed(2)}.
        </span>
      )}
    </div>
  );
}

/**
 * Portalled to <body> deliberately.
 *
 * ConfirmDialog positions itself `fixed inset-0`, which means "the viewport"
 * only while no ancestor establishes a containing block. The top bar sets
 * ``, and a non-`none` backdrop-filter makes an element the
 * containing block for its fixed-position descendants exactly like `transform`
 * does — so rendered in place, this confirmation would lay itself out inside a
 * ~60px header strip instead of centred on the screen. A modal that asks
 * whether to move real money is not a thing to leave depending on the blur
 * setting of whatever renders it.
 */
function TransferConfirm({ t }: { t: Transfer }) {
  const { src, dst, parsed } = t;
  if (!t.confirming) return null;
  return createPortal((
    // Tagged so the top-bar popover's click-away can tell "a click into the
    // confirmation" from "a click outside the popover" — the portal puts this
    // outside the popover's DOM subtree, where containment checks cannot see it.
    <div data-shard-modal>
    <ConfirmDialog
      open={t.confirming}
      danger
      title="Move collateral between exchanges?"
      confirmLabel={`Move $${Number.isFinite(parsed) ? parsed.toFixed(2) : '0.00'}`}
      onClose={() => t.setConfirming(false)}
      onConfirm={() => void t.run()}
      body={(
        <div className="space-y-2">
          <p>
            This moves{' '}
            <span className="font-medium text-white">
              ${Number.isFinite(parsed) ? parsed.toFixed(2) : '0.00'}
            </span>{' '}
            of real collateral from{' '}
            <span className="font-medium text-white">{src?.name}</span> to{' '}
            <span className="font-medium text-white">{dst?.name}</span>.
          </p>
          <p className="flex items-start gap-1.5 text-krypt-warn">
            <AlertTriangle className="mt-px h-3.5 w-3.5 shrink-0" />
            <span>
              Money on {dst?.name} can only back orders on {dst?.name}.
              Kalshi does not move it back on its own — you would return it
              the same way.
            </span>
          </p>
        </div>
      )}
    />
    </div>
  ), document.body);
}

/** The shard rail (python/shard_rail.py): before a live buy, the app moves
 *  the shortfall onto the exchange the market trades on. On unless switched
 *  off; the daily cap bounds the app's and the AI agents' moves together. */
function AutoMoveRow() {
  const { config, refresh } = useApp();
  if (!config) return null;
  const on = config.shardAutoMove !== false;
  const cap = config.shardAutoMoveMaxUsdDay ?? 1000;
  const save = (patch: Partial<typeof config>) =>
    void window.krypt.config.update(patch as never).then(() => refresh.state());
  return (
    <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1.5 border-t border-krypt-border pt-2 text-xs">
      <label className="flex cursor-pointer items-center gap-2">
        <input type="checkbox" checked={on} onChange={(e) => save({ shardAutoMove: e.target.checked })} />
        <span className="text-white">Move funds for live orders automatically</span>
      </label>
      {on && (
        <span className="flex items-center gap-1.5 text-krypt-dim">
          up to
          <span className="w-24">
            <NumberInput prefix="$" min={1} max={10_000_000} value={cap}
              onChange={(v) => save({ shardAutoMoveMaxUsdDay: v })} />
          </span>
          a day, with your AI agents' moves
        </span>
      )}
      <span className="basis-full text-xs leading-relaxed text-krypt-muted">
        {on
          ? "Before a live buy, if its market's exchange can't cover it, the app moves just the shortfall from the exchange with the most cash. The money stays in your account."
          : 'Off: an order on an exchange without enough cash is refused by Kalshi until you move funds yourself.'}
      </span>
    </div>
  );
}

export function ShardBalances({
  shards, transferUrl, onDone, className,
}: {
  shards: ShardCash[];
  transferUrl: string;
  onDone?: () => void;
  className?: string;
}) {
  const { config } = useApp();
  const autoMoveOn = config?.shardAutoMove !== false;
  const t = useShardTransfer(shards, onDone);
  const [open, setOpen] = useState(false);
  const { sorted } = t;

  // Only ONE shard means there is nothing to split or move between.
  if (sorted.length < 2) return null;

  const anyEmpty = sorted.some((s) => s.cashUsd <= 0);
  const auto = autoMoveOn;

  return (
    <div className={cls('rounded-lg border border-krypt-border bg-krypt-surface px-3 py-2', className)}>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5">
        <span className="flex items-center gap-1.5 text-xs first-letter:uppercase text-krypt-muted">
          <Wallet className="h-3.5 w-3.5" />
          Cash by exchange
        </span>

        {sorted.map((s) => (
          <span key={s.index} className="flex items-baseline gap-1.5 font-mono text-xs">
            <span className="text-krypt-dim">{s.name}</span>
            <span className={s.cashUsd > 0 ? 'text-white' : 'text-krypt-loss'}>
              ${s.cashUsd.toFixed(2)}
            </span>
          </span>
        ))}

        <button
          onClick={() => setOpen((v) => !v)}
          className="ml-auto rounded border border-krypt-border px-2 py-0.5 text-xs hover:bg-krypt-surface2"
        >
          {open ? 'Close' : 'Move funds'}
        </button>
      </div>

      {/* Kalshi does not rebalance for retail accounts, so an order can be
          refused for collateral while the account total looks healthy. */}
      {anyEmpty && !open && !auto && (
        <div className="mt-1.5 flex items-start gap-1.5 text-xs leading-relaxed text-krypt-muted">
          <AlertTriangle className="mt-px h-3 w-3 shrink-0 text-krypt-warn" />
          <span>
            An exchange holding $0.00 cannot back an order on the markets it
            hosts, whatever your total says — Kalshi allocates collateral per
            exchange and does not move it for you.
          </span>
        </div>
      )}

      <AutoMoveRow />

      {open && (
        <div className="mt-2 border-t border-krypt-border pt-2">
          <TransferControls t={t} transferUrl={transferUrl} />
        </div>
      )}

      <TransferConfirm t={t} />
    </div>
  );
}

/**
 * The top-bar strip: every exchange's cash, and a swap that opens where you
 * already are.
 *
 * This lives in the chrome rather than on a page because the question it
 * answers — "can the order I am about to place actually fill?" — arrives while
 * you are looking at a market, not while you are looking at a balance screen.
 * Sending a user to My Book to find out, and to a second page to fix it, is
 * how a $0 shard turns into a support report.
 */
export function ShardStrip({
  shards, transferUrl, onDone, className,
}: {
  shards: ShardCash[];
  transferUrl: string;
  onDone?: () => void;
  className?: string;
}) {
  const t = useShardTransfer(shards, onDone);
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);
  const { sorted } = t;

  // Escape closes, and so does a click anywhere outside.
  //
  // The click-away is a document listener rather than the usual full-screen
  // `fixed inset-0` catcher, because the top bar sets `` and a
  // non-`none` backdrop-filter makes that element the containing block for its
  // fixed-position descendants. The catcher would therefore cover only the
  // header strip, and a click on the page below it would leave the popover
  // stuck open. Both listeners are bound only while open so they cannot
  // swallow input from anything else.
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    const onDown = (e: MouseEvent) => {
      const el = wrapRef.current;
      // The confirmation is portalled to <body> and so is NOT inside the
      // wrapper — closing on a click into it would tear down the dialog
      // mid-decision. It closes itself.
      if (el && !el.contains(e.target as Node)
          && !(e.target as Element | null)?.closest?.('[data-shard-modal]')) {
        setOpen(false);
      }
    };
    window.addEventListener('keydown', onKey);
    document.addEventListener('mousedown', onDown);
    return () => {
      window.removeEventListener('keydown', onKey);
      document.removeEventListener('mousedown', onDown);
    };
  }, [open]);

  // Nothing to swap between, so nothing to say. The account total in the stats
  // block beside this already covers the single-shard case.
  if (sorted.length < 2) return null;

  return (
    <div ref={wrapRef} className={cls('relative flex min-w-0 items-center gap-2', className)}>
      {/* One line per exchange, not a label-over-value stack.
          Kalshi runs four engines today and adds them incrementally, so this
          list only grows — and it shares the header with the account stats,
          Restart and Start Trading. Stacked two-line entries measured wide
          enough to push those off at 1366px, which is a common laptop width
          and the one this was reported at. Inline chips fit four comfortably
          and would fit six.
          That stopped holding once the bar also carried the Paper/Live switch
          and Stop all: at the default 1380px window three funded exchanges
          broke "Move cash" onto two lines, and at the 1100px minimum they
          pushed Pause off the window (measured 2026-12-27). So this row is the
          part that gives: it is one line high and wraps, and what wraps is
          clipped, so a chip shows whole or not at all. Every exchange is in
          the Move cash panel either way. */}
      <div className="hidden h-4 min-w-0 flex-wrap items-center justify-end gap-x-2.5 gap-y-2 overflow-hidden lg:flex" data-testid="shard-chips">
        {/* Holds the first line, so a first chip that does not fit wraps away
            like the rest instead of showing its right half ("al $322.22"). */}
        <span aria-hidden className="-mr-2.5 h-4 w-0" />
        {sorted.map((s) => (
          <span
            key={s.index}
            title={`${s.name}: $${s.cashUsd.toFixed(2)}`}
            className="flex items-baseline gap-1 whitespace-nowrap font-mono text-xs"
          >
            {/* The real Kalshi name, truncated for width rather than
                abbreviated into something the exchange does not call itself
                ("tennis & baseball" is its actual name). Full string on hover. */}
            <span className="max-w-[4.5rem] truncate text-krypt-dim">{s.name}</span>
            {/* An exchange at zero is dimmed, not alarmed: three of four
                sitting empty is the NORMAL shape of a Kalshi account, and
                painting the usual state in loss-red trains the eye to ignore
                it. It turns red only where it is load-bearing — the card on
                My Book, next to the sentence explaining what it costs you. */}
            <span className={s.cashUsd > 0 ? 'text-white' : 'text-krypt-muted'}>
              ${s.cashUsd.toFixed(2)}
            </span>
          </span>
        ))}
      </div>

      <button
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-label="Move cash between exchanges"
        title="Move cash between exchanges"
        className={cls(
          'inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md border px-2 py-1 text-xs transition-colors',
          open
            ? 'border-krypt-borderHi bg-white/5 text-white'
            : 'border-krypt-border text-krypt-muted hover:border-krypt-borderHi hover:bg-white/5 hover:text-white',
        )}
      >
        <ArrowLeftRight className="h-3.5 w-3.5" />
        Move cash
      </button>

      {/* Near-opaque on purpose: this hangs out of the glass top bar,
          which is its backdrop root, so a backdrop blur here would frost
          only the bar and leave the part over the page see-through. */}
      {open && (
        <div className="absolute right-0 top-full z-40 mt-2 w-[26rem] rounded-lg border border-white/10 bg-[rgba(17,16,28,0.96)] p-3">
          <div className="mb-2 flex items-center gap-1.5 text-xs first-letter:uppercase text-krypt-muted">
            <Wallet className="h-3.5 w-3.5" />
            Move cash between exchanges
          </div>
          <TransferControls t={t} transferUrl={transferUrl} />
          <p className="mt-2 text-xs leading-relaxed text-krypt-muted">
            Kalshi holds collateral per exchange and never moves it for you, so
            an order fills only against the exchange hosting its market — your
            total is not what any one order can spend.
          </p>
        </div>
      )}

      <TransferConfirm t={t} />
    </div>
  );
}
