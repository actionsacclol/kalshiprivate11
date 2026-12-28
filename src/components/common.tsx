import { ReactNode, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Share2 } from 'lucide-react';
import { cls } from '../utils/format';
import { shareToX, X_PROFILE } from '../utils/share';
import { GlassPanel } from './glass/GlassPanel';
import { GLASS_TINTS } from './glass/glassPresets';
import { GlassButton } from './glass/GlassButton';
import { GlassSwitch } from './glass/GlassSwitch';

/**
 * Dialogs render into <body>, so no ancestor (a transform, a filter, an
 * `overflow: hidden` card) can become their containing block and lay a
 * "full-screen" overlay out inside itself.
 */
export function DialogShell({
  onClose, maxWidth, children,
}: { onClose: () => void; maxWidth: string; children: ReactNode }) {
  return createPortal(
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/45 p-4"
      onMouseDown={onClose}
    >
      <GlassPanel
        preset="modal"
        tint={GLASS_TINTS.modal}
        className={cls('glass-pop w-full rounded-2xl p-5', maxWidth)}
        onMouseDown={(e) => e.stopPropagation()}
      >
        {children}
      </GlassPanel>
    </div>,
    document.body,
  );
}

/**
 * A larger dialog for multi-step flows (the setup wizards). Unlike the small
 * dialogs it does NOT close on a backdrop click: a stray click halfway
 * through pasting a key would throw the user's progress away. Escape and the
 * flow's own buttons close it.
 */
export function Modal({
  open, onClose, maxWidth = 'max-w-xl', children,
}: { open: boolean; onClose: () => void; maxWidth?: string; children: ReactNode }) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent): void => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);
  if (!open) return null;
  return createPortal(
    <div className="fixed inset-0 z-50 grid place-items-center overflow-y-auto bg-black/45 p-4">
      <GlassPanel
        preset="modal"
        tint={GLASS_TINTS.modal}
        className={cls('glass-pop w-full rounded-2xl p-6', maxWidth)}
      >
        {children}
      </GlassPanel>
    </div>,
    document.body,
  );
}

/**
 * In-app text-entry dialog. Electron's renderer does NOT support window.prompt()
 * (it returns null / throws), so every prompt-based name entry silently failed.
 * Use this controlled modal instead of window.prompt.
 */
export function NameDialog({
  open, title, label, initialValue = '', placeholder, confirmLabel = 'Save',
  onSubmit, onClose,
}: {
  open: boolean;
  title: string;
  label?: string;
  initialValue?: string;
  placeholder?: string;
  confirmLabel?: string;
  onSubmit: (value: string) => void;
  onClose: () => void;
}) {
  const [value, setValue] = useState(initialValue);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setValue(initialValue);
    const t = setTimeout(() => {
      inputRef.current?.focus();
      inputRef.current?.select();
    }, 30);
    return () => clearTimeout(t);
  }, [open, initialValue]);

  if (!open) return null;

  const submit = (): void => {
    const v = value.trim();
    if (!v) return;
    onSubmit(v);
  };

  return (
    <DialogShell onClose={onClose} maxWidth="max-w-sm">
        <h3 className="text-sm font-semibold text-white">{title}</h3>
        {label && <p className="mt-1 text-xs text-krypt-muted">{label}</p>}
        <input
          ref={inputRef}
          value={value}
          placeholder={placeholder}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') { e.preventDefault(); submit(); }
            else if (e.key === 'Escape') { e.preventDefault(); onClose(); }
          }}
          className="krypt-input mt-3 w-full"
        />
        <div className="mt-4 flex justify-end gap-2">
          <GlassButton onClick={onClose}>Cancel</GlassButton>
          <GlassButton variant="primary" onClick={submit} disabled={!value.trim()}>
            {confirmLabel}
          </GlassButton>
        </div>
    </DialogShell>
  );
}

export function ConfirmDialog({
  open, title, body, confirmLabel = 'Confirm', cancelLabel = 'Cancel', danger,
  onConfirm, onClose,
}: {
  open: boolean;
  title: string;
  body: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  onConfirm: () => void;
  onClose: () => void;
}) {
  if (!open) return null;
  return (
    <DialogShell onClose={onClose} maxWidth="max-w-md">
        <h3 className="text-sm font-semibold text-white">{title}</h3>
        <div className="mt-2 text-xs leading-relaxed text-white/70">{body}</div>
        <div className="mt-4 flex justify-end gap-2">
          <GlassButton onClick={onClose}>{cancelLabel}</GlassButton>
          <GlassButton variant={danger ? 'danger' : 'primary'} onClick={onConfirm}>
            {confirmLabel}
          </GlassButton>
        </div>
    </DialogShell>
  );
}

export function Page({
  title, subtitle, actions, children,
}: {
  title: string;
  subtitle?: string;
  actions?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="flex h-full flex-col">
      <div className="flex shrink-0 items-start justify-between gap-6 px-6 pb-4 pt-5">
        <div>
          <h2 className="text-xl font-semibold text-white">{title}</h2>
          {subtitle && (
            <p className="mt-1 max-w-3xl text-sm text-krypt-muted">{subtitle}</p>
          )}
        </div>
        {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
      </div>
      <div className="flex-1 overflow-y-auto px-6 pb-8">{children}</div>
    </div>
  );
}

export function Card({
  className, children, header, footer,
}: {
  className?: string;
  children: ReactNode;
  header?: ReactNode;
  footer?: ReactNode;
}) {
  return (
    <div className={cls('krypt-card', className)}>
      {header && (
        <div className="-mx-5 -mt-5 mb-4 rounded-t-2xl border-b border-krypt-border px-5 py-3">
          {header}
        </div>
      )}
      {children}
      {footer && (
        <div className="-mx-5 -mb-5 mt-4 rounded-b-2xl border-t border-krypt-border px-5 py-3">
          {footer}
        </div>
      )}
    </div>
  );
}

export function StatCard({
  label, value, hint, accent, className,
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  accent?: 'good' | 'bad' | 'warn' | 'neutral';
  className?: string;
}) {
  return (
    <div className={cls('krypt-flat px-4 py-3', className)}>
      <div className="text-xs text-krypt-muted">{label}</div>
      <div className={cls('mt-1 font-mono text-xl font-medium tabular-nums', STAT_TONE[accent ?? 'neutral'])}>{value}</div>
      {hint && <div className="mt-1 text-xs text-krypt-dim">{hint}</div>}
    </div>
  );
}

const STAT_TONE: Record<'good' | 'bad' | 'warn' | 'neutral', string> = {
  neutral: 'text-white', good: 'text-krypt-win', bad: 'text-krypt-loss', warn: 'text-krypt-warn',
};

export function ShareableStat({
  label, value, hint, accent, className, shareText,
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  accent?: 'good' | 'bad' | 'warn' | 'neutral';
  className?: string;
  shareText: string;
}) {
  return (
    <div className={cls('relative', className)}>
      <StatCard label={label} value={value} hint={hint} accent={accent} />
      <ShareButton text={shareText} className="absolute right-3 top-3" />
    </div>
  );
}

export function ShareButton({
  text, className, size = 'sm',
}: {
  text: string;
  className?: string;
  size?: 'sm' | 'xs';
}) {
  const sz = size === 'xs' ? 'h-6 w-6' : 'h-7 w-7';
  const ic = size === 'xs' ? 'h-3 w-3' : 'h-3.5 w-3.5';
  return (
    <button
      onClick={() => void shareToX(text)}
      title={`Share to ${X_PROFILE}`}
      className={cls(
        'grid place-items-center rounded-md text-krypt-muted transition-colors hover:bg-white/[0.08] hover:text-white',
        sz,
        className,
      )}
    >
      <Share2 className={ic} />
    </button>
  );
}

export function Empty({
  title, description, action,
}: { title: string; description?: string; action?: ReactNode }) {
  return (
    <div className="grid place-items-center rounded-lg border border-dashed border-krypt-border p-8 text-center">
      <div>
        <div className="text-base font-medium text-white">{title}</div>
        {description && <p className="mt-1 max-w-md text-sm text-krypt-muted">{description}</p>}
        {action && <div className="mt-4">{action}</div>}
      </div>
    </div>
  );
}

export function Switch({
  checked, onChange, label, description, disabled, ariaLabel,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  label?: string;
  description?: string;
  disabled?: boolean;
  /** Names a switch that has no label of its own (its text sits beside it). */
  ariaLabel?: string;
}) {
  // No text of its own: just the switch. The bordered full-width row below
  // wrapped onto a line of its own inside the Multi-Run runner header and the
  // two Settings rows that use a bare switch, as an empty box with a thumb.
  if (!label && !description) {
    return (
      <span className="inline-flex shrink-0 items-center">
        <GlassSwitch checked={checked} onCheckedChange={onChange} disabled={disabled} ariaLabel={ariaLabel} width={44} height={24} />
      </span>
    );
  }
  // The row stays one big click target (as the old <button> row was); the
  // thumb is the library's glass switch, where the lens IS the thumb. The
  // switch owns its own clicks/drags, so the row ignores events from inside
  // it — otherwise one tap would toggle twice. Keyboard users get the real
  // <input role="switch"> inside GlassSwitch.
  return (
    <div
      onClick={() => { if (!disabled) onChange(!checked); }}
      className={cls(
        'flex w-full cursor-pointer select-none items-center justify-between gap-4 rounded-md border border-krypt-border p-3 text-left transition-colors hover:border-krypt-borderHi',
        disabled && 'cursor-not-allowed',
      )}
    >
      {/* Dim the text only: GlassSwitch dims itself when disabled, and a
          row-level opacity on top would take the thumb down to ~20%. */}
      <div className={cls('flex-1', disabled && 'opacity-50')}>
        {label && <div className="text-sm text-white">{label}</div>}
        {description && (
          <div className="mt-0.5 text-xs text-krypt-muted">{description}</div>
        )}
      </div>
      <div className="shrink-0" onClick={(e) => e.stopPropagation()}>
        <GlassSwitch
          checked={checked}
          onCheckedChange={onChange}
          disabled={disabled}
          ariaLabel={label}
          width={44}
          height={24}
        />
      </div>
    </div>
  );
}

/**
 * Local-optimistic mirror of a config-backed value, for multi-step editors
 * (multi-selects, day/category pickers, list builders).
 *
 * Without this, every edit recomputes the whole value from the last-broadcast
 * `config` prop — but `config.update` is an async IPC round-trip, so two quick
 * edits both build on the pre-first-edit snapshot and the first silently
 * reverts ("I unchecked two boxes but the first re-checked itself"). Editing
 * `local` makes each step build on the previous one. We re-seed from the prop
 * only when the external value genuinely changes (compared by JSON), so the
 * backend echoing our own write back is a no-op and never snaps a pending edit
 * away — the same self-snap-back this file's scalar inputs already guard for.
 */
export function useOptimisticValue<T>(
  value: T,
  onCommit: (next: T) => void | Promise<void>,
): [T, (next: T) => void] {
  const [local, setLocal] = useState<T>(value);
  // Keyed on the serialized value, not `value` itself: arrays/objects get a
  // fresh reference every render, which would clobber an in-flight optimistic
  // edit on each render. Only a real external change should re-seed.
  const key = JSON.stringify(value ?? null);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { setLocal(value); }, [key]);
  // A refused write never changes `value`, so the re-seed above never fires
  // and `local` would keep showing the edit the backend turned down. When the
  // LATEST commit rejects, fall back to whatever the prop says now. (An older
  // commit's failure is left alone: a newer edit already superseded it.)
  const valueRef = useRef(value);
  valueRef.current = value;
  const seq = useRef(0);
  const apply = (next: T): void => {
    setLocal(next);
    const mine = ++seq.current;
    const rollback = (): void => {
      if (mine === seq.current) setLocal(valueRef.current);
    };
    try {
      void Promise.resolve(onCommit(next)).catch(rollback);
    } catch {
      rollback();
    }
  };
  return [local, apply];
}

export function NumberInput({
  value, onChange, min, max, suffix, prefix, disabled,
}: {
  value: number;
  onChange: (v: number) => void;
  min?: number;
  max?: number;
  step?: number;
  suffix?: string;
  prefix?: string;
  disabled?: boolean;
}) {
  // Local text buffer committed on blur/Enter (type=text so a trailing "0." or
  // "-" survives mid-type) — a controlled type=number bound to round-tripped
  // config snapped values back on every keystroke, making decimals un-typeable.
  const [text, setText] = useState(String(Number.isFinite(value) ? value : 0));
  useEffect(() => { setText(String(Number.isFinite(value) ? value : 0)); }, [value]);
  const commit = (): void => {
    let n = parseFloat(text);
    if (!Number.isFinite(n)) { setText(String(Number.isFinite(value) ? value : 0)); return; }
    if (min != null) n = Math.max(min, n);
    if (max != null) n = Math.min(max, n);
    if (n !== value) onChange(n);
    setText(String(n));
  };
  return (
    <div className={cls('relative', disabled && 'opacity-50')}>
      {prefix && (
        <span className="absolute left-3 top-1/2 -translate-y-1/2 text-xs text-krypt-dim">
          {prefix}
        </span>
      )}
      <input
        type="text"
        inputMode="decimal"
        value={text}
        disabled={disabled}
        onChange={(e) => setText(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur(); }}
        className={cls(
          'krypt-input font-mono',
          prefix && 'pl-7',
          suffix && 'pr-12',
          disabled && 'cursor-not-allowed',
        )}
      />
      {suffix && (
        <span className="absolute right-3 top-1/2 -translate-y-1/2 text-xs text-krypt-dim">
          {suffix}
        </span>
      )}
    </div>
  );
}

/** Edits a stored 0–1 fraction but shows/accepts it as a human percent (e.g. 0.02 ⇄ "2%"). */
export function PercentInput({
  value, onChange, step = 1, min = 0, max = 100, disabled,
}: {
  value: number;
  onChange: (fraction: number) => void;
  step?: number;
  min?: number;
  max?: number;
  disabled?: boolean;
}) {
  return (
    <NumberInput
      value={Math.round((value || 0) * 10000) / 100}
      step={step}
      min={min}
      max={max}
      suffix="%"
      disabled={disabled}
      onChange={(v) => onChange(v / 100)}
    />
  );
}

/** Settings most people never touch. `note` says what is set in here, so a
 *  closed box can never hide something that changes what the bot does. */
export function Advanced({ note, children }: { note?: string; children: ReactNode }) {
  return (
    <details className="group mt-3">
      <summary className="cursor-pointer select-none text-xs text-krypt-muted transition-colors hover:text-white">
        Advanced{note && <span className="ml-2 text-krypt-warn">{note}</span>}
      </summary>
      <div className="mt-3">{children}</div>
    </details>
  );
}

export function Section({
  title, description, children,
}: { title: string; description?: string; children: ReactNode }) {
  return (
    <div className="mb-6">
      <div className="mb-3">
        <h3 className="text-sm font-semibold text-white">
          {title}
        </h3>
        {description && (
          <p className="mt-0.5 max-w-3xl text-xs text-krypt-muted">{description}</p>
        )}
      </div>
      {children}
    </div>
  );
}
