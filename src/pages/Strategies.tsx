import { useRef, useState } from 'react';
import type { ReactNode } from 'react';
import {
  Check, Copy, Download, FolderOpen, Pencil, Save, Trash2, Upload,
} from 'lucide-react';
import { useApp } from '../state/AppStateProvider';
import { useToast } from '../state/ToastProvider';
import { NameDialog, Page, Section } from '../components/common';
import { cls, fmtDateTime, fmtUsd } from '../utils/format';
import type { Profile } from '@shared/types';
import type { PageId } from '../App';
import { publishActivity } from '../state/activity';
import { userMessage } from '../utils/errors';

const ENGINES = [
  { crypto: false, title: 'Main bot', description: 'How it follows big trades and sudden moves. Save one with the button above.' },
  { crypto: true, title: '15m crypto', description: 'Save one on the 15m Crypto page.' },
];

// Only strategies the user or their AI made live here. The app used to ship
// ranked presets with backtested-edge chips from a small in-sample history; a
// later 13.7k-signal audit measured their whale leg net-negative after fees and
// their momentum leg at zero. A ranked card with a green number is the first
// thing a new user would size real money off, so the page now holds no number
// it can't stand behind — just the user's own snapshots.
export function StrategiesPage({ onNav }: { onNav: (p: PageId) => void }) {
  const { state, refresh } = useApp();
  const toast = useToast();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [saveOpen, setSaveOpen] = useState(false);
  const [renameTarget, setRenameTarget] = useState<Profile | null>(null);

  const saveCurrent = async (name: string): Promise<void> => {
    setSaveOpen(false);
    const r = await window.krypt.profiles.save(name);
    if (r.ok) {
      toast.success(r.message || `Saved "${name}"`);
      await refresh.state();
    } else toast.error(r.message || 'Could not save this setup');
  };

  const applyProfile = async (p: Profile): Promise<void> => {
    setBusyId(p.id);
    try {
      const r = await window.krypt.profiles.apply(p.id);
      publishActivity(() => (r.ok ? { kind: 'preset', what: 'profile', name: p.name, ok: true } : null));
      if (r.ok) {
        toast.success(r.message || `Applied "${p.name}"`);
        await refresh.state();
      } else toast.error(r.message || 'Failed');
    } finally {
      setBusyId(null);
    }
  };

  const renameProfile = async (name: string): Promise<void> => {
    const target = renameTarget;
    setRenameTarget(null);
    if (!target || name === target.name) return;
    const r = await window.krypt.profiles.rename(target.id, name);
    if (r.ok) {
      toast.success('Renamed');
      await refresh.state();
    } else toast.error(r.message || 'Failed');
  };

  const deleteProfile = async (p: Profile): Promise<void> => {
    if (!window.confirm(`Delete your setup "${p.name}"?`)) return;
    const r = await window.krypt.profiles.delete(p.id);
    if (r.ok) {
      toast.success('Deleted');
      await refresh.state();
    } else toast.error(r.message || 'Failed');
  };

  const duplicateProfile = async (p: Profile): Promise<void> => {
    const r = await window.krypt.profiles.duplicate(p.id);
    if (r.ok) {
      toast.success('Duplicated');
      await refresh.state();
    } else toast.error(r.message || 'Failed');
  };

  const updateProfile = async (p: Profile): Promise<void> => {
    const r = await window.krypt.profiles.update(p.id);
    if (r.ok) {
      toast.success(`Updated "${p.name}" to your current settings`);
      await refresh.state();
    } else toast.error(r.message || 'Failed');
  };

  const shareProfile = async (p: Profile): Promise<void> => {
    const r = await window.krypt.profiles.export(p.id);
    if (!r.ok || !r.data) {
      toast.error(r.message || 'Export failed');
      return;
    }
    const blob = new Blob([r.data], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${p.name.replace(/[^a-z0-9-_]+/gi, '_')}.kryptprofile.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast.success(`Exported "${p.name}" — share the .json file`);
  };

  // Import only adds the setup to the list. Someone else's file changing
  // what the bot trades should take a deliberate Apply, not a file picker.
  const importHandler = async (e: React.ChangeEvent<HTMLInputElement>): Promise<void> => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const r = await window.krypt.profiles.import(await file.text());
      if (r.ok) {
        toast.success(r.data ? `Imported "${r.data.name}" — Apply it when you're ready` : (r.message || 'Imported'));
        await refresh.state();
      } else toast.error(r.message || 'Import failed');
    } catch (err: any) {
      toast.error(userMessage(err, 'Read failed'));
    } finally {
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  };

  const profiles = state?.customProfiles ?? [];
  // Each engine has its own active marker: a 15m profile is never the main
  // engine's active one and vice-versa.
  const isActive = (p: Profile): boolean => (p.kind === 'crypto15m'
    ? state?.activeCrypto15mProfileId === p.id
    : state?.activeProfileId === p.id);

  const renderCard = (p: Profile): ReactNode => {
    const active = isActive(p);
    const crypto = p.kind === 'crypto15m';
    return (
      <div
        key={p.id}
        className={cls(
          'rounded-lg border bg-krypt-surface p-4 transition-colors',
          active
            ? 'border-krypt-accent'
            : 'border-krypt-border hover:border-krypt-borderHi',
        )}
      >
        <div className="flex items-start gap-3">
          <div className={cls(
            'grid h-10 w-10 place-items-center rounded-lg',
            active ? 'bg-krypt-accent text-white' : 'bg-krypt-surface2 text-krypt-muted',
          )}>
            <FolderOpen className="h-4 w-4" />
          </div>
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-medium text-white">{p.name}</div>
            <div className="text-xs text-krypt-muted">
              Updated {fmtDateTime(p.updatedAt)}
            </div>
            {p.description && <p className="mt-1 text-xs text-krypt-dim">{p.description}</p>}
          </div>
        </div>

        <div className={cls('mt-3 grid gap-2 text-xs', crypto ? 'grid-cols-3' : 'grid-cols-2')}>
          {crypto ? (
            <>
              <Stat label="buys" value={p.config.crypto15mUseRules ? 'rules' : (p.config.crypto15mDirectionMode ?? 'favorite')} />
              <Stat label="from" value={centsOf(p.config.crypto15mEntryThreshold)} />
              <Stat label="stop" value={centsOf(p.config.crypto15mExitThreshold)} />
            </>
          ) : (
            <>
              <Stat label="max per trade" value={fmtUsd(p.config.hardMaxPositionUsd)} />
              <Stat label="max open" value={`${p.config.maxOpenPositions}`} />
            </>
          )}
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-1.5">
          {active ? (
            <span className="krypt-pill border-krypt-accent/40 bg-krypt-accent/10 text-krypt-accent">
              <Check className="h-3 w-3" /> Active
            </span>
          ) : (
            <button
              onClick={() => applyProfile(p)}
              disabled={busyId === p.id}
              className="krypt-btn-primary text-xs"
            >
              Apply
            </button>
          )}
          <button onClick={() => setRenameTarget(p)} className="krypt-btn-ghost text-xs">
            <Pencil className="h-3.5 w-3.5" /> Rename
          </button>
          <button
            onClick={() => void updateProfile(p)}
            className="krypt-btn-ghost text-xs"
            title="Overwrite this setup with your current settings"
          >
            <Save className="h-3.5 w-3.5" /> Update
          </button>
          <button onClick={() => void duplicateProfile(p)} className="krypt-btn-ghost text-xs">
            <Copy className="h-3.5 w-3.5" /> Duplicate
          </button>
          <button
            onClick={() => void shareProfile(p)}
            className="krypt-btn-ghost text-xs"
            title="Export to a .json file you can share or import elsewhere"
          >
            <Download className="h-3.5 w-3.5" /> Share
          </button>
          <button
            onClick={() => deleteProfile(p)}
            className="krypt-btn-ghost text-xs text-krypt-loss/80 hover:text-krypt-loss"
          >
            <Trash2 className="h-3.5 w-3.5" /> Delete
          </button>
        </div>
      </div>
    );
  };

  return (
    <Page
      title="Saved setups"
      subtitle="The bot's settings, saved under a name, so you can try something else and switch back. None has a proven edge: run anything new in Paper first."
      actions={
        <>
          <input
            ref={fileInputRef}
            type="file"
            accept="application/json,.json"
            className="hidden"
            onChange={(e) => void importHandler(e)}
          />
          <button onClick={() => fileInputRef.current?.click()} className="krypt-btn-default">
            <Upload className="h-4 w-4" /> Import
          </button>
          <button onClick={() => setSaveOpen(true)} className="krypt-btn-primary">
            <Save className="h-4 w-4" /> Save current settings
          </button>
        </>
      }
    >
      {profiles.length === 0 ? (
        <div className="rounded-lg border border-dashed border-white/10 bg-white/[0.015] p-6">
          <div className="text-base font-medium text-white">Nothing saved yet</div>
          <p className="mt-1 max-w-2xl text-sm text-krypt-muted">
            Set the bot up the way you like in Settings, then save it here. Want it to trade your own idea
            instead? Make a strategy.
          </p>
          <div className="mt-4 flex flex-wrap gap-2">
            <button onClick={() => setSaveOpen(true)} className="krypt-btn-primary text-xs">
              <Save className="h-3.5 w-3.5" /> Save current settings
            </button>
            <button onClick={() => onNav('settings')} className="krypt-btn-default text-xs">Open Settings</button>
            <button onClick={() => onNav('scripts')} className="krypt-btn-default text-xs">Open Strategies</button>
          </div>
          <p className="mt-4 text-xs text-krypt-dim">
            Have a <span className="font-mono">.kryptprofile.json</span> someone shared? Use Import above.
          </p>
        </div>
      ) : (
        <>
          {ENGINES.map(({ crypto, title, description }) => {
            const list = profiles.filter((p) => (p.kind === 'crypto15m') === crypto);
            return list.length > 0 && (
              <Section key={title} title={title} description={description}>
                <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">{list.map(renderCard)}</div>
              </Section>
            );
          })}
        </>
      )}

      <NameDialog
        open={saveOpen}
        title="Save current settings"
        label="Give this snapshot of your settings a name."
        placeholder="e.g. My small-balance sports config"
        confirmLabel="Save"
        onSubmit={(name) => void saveCurrent(name)}
        onClose={() => setSaveOpen(false)}
      />
      <NameDialog
        open={renameTarget !== null}
        title="Rename setup"
        initialValue={renameTarget?.name ?? ''}
        confirmLabel="Rename"
        onSubmit={(name) => void renameProfile(name)}
        onClose={() => setRenameTarget(null)}
      />
    </Page>
  );
}

const centsOf = (v: number | undefined): string => (v == null ? '—' : `${Math.round(v * 100)}¢`);

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-md border border-krypt-border bg-krypt-surface2 px-2 py-1">
      <div className="text-xs first-letter:uppercase text-krypt-dim">{label}</div>
      <div className="font-mono text-xs text-white">{value}</div>
    </div>
  );
}
