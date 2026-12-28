import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Bot, Brain as BrainIcon, Pencil, Pin, PinOff, Plus, Search, Trash2 } from 'lucide-react';
import {
  BRAIN_BODY_MAX, BRAIN_KINDS, BRAIN_TITLE_MAX,
  type BrainData, type BrainKind, type BrainNote, type BrainTest,
} from '@shared/brain';
import type { UserScript } from '@shared/types';
import { verdictTitle } from '../components/BacktestVerdict';
import { Card, ConfirmDialog, Empty, Modal, Page, Switch } from '../components/common';
import { useApp } from '../state/AppStateProvider';
import type { PageId } from '../state/lastPage';
import { useToast } from '../state/ToastProvider';
import { userMessage } from '../utils/errors';
import { cls, fmtRelative } from '../utils/format';

/**
 * The Brain: what you and your AIs have written down about making strategies
 * here, and the app's own log of every strategy test (python/brain.py).
 *
 * A new chat knows nothing: before this page each AI started from the guide,
 * tried what the last one had tried, and its findings went with its
 * conversation. Agents read this with `get_brain` and add to it with
 * `save_brain_note`; this page is the same store, with the two things only the
 * user may do: delete a note, and pin one so everybody reads it first.
 */

const KINDS: Record<BrainKind, { label: string; description: string; chip: string }> = {
  research: {
    label: 'Research',
    description: 'A finding about the data, a coin or a market, with the numbers and dates it rests on.',
    chip: 'bg-sky-400/10 text-sky-300',
  },
  failed: {
    label: 'What does not work',
    description: 'An idea that was tested and did not hold up, so nobody tries it again.',
    chip: 'bg-krypt-loss/10 text-krypt-loss',
  },
  lesson: {
    label: 'What was learned',
    description: 'What a result taught: why something worked or broke.',
    chip: 'bg-krypt-accent/10 text-krypt-accent',
  },
  practice: {
    label: 'Best practices',
    description: 'How to work: a habit that keeps tests honest and strategies safe.',
    chip: 'bg-krypt-win/10 text-krypt-win',
  },
};

/** What a test ran on, by the engine's id for it. */
const DATA: Record<string, { label: string }> = {
  recorded: { label: 'Own recordings' },
  'late-snapshots': { label: 'Old recordings, prices late' },
  mixed: { label: 'Own recordings, some late' },
  history: { label: 'Downloaded, one price a minute' },
  'history-trades': { label: 'Downloaded, with every trade' },
  'history-mixed': { label: 'Downloaded, part with trades' },
};

type Tab = 'all' | BrainKind | 'tests';

const ago = (epochSec: number): string => fmtRelative(new Date(epochSec * 1000).toISOString());
const cents = (v: number | null): string => (v == null ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(1)}¢`);

function Author({ who, name }: { who: string; name: string | null }) {
  if (who === 'you') return <span>You</span>;
  return (
    <span className="inline-flex items-center gap-1">
      <Bot className="h-3 w-3" />
      {name ?? 'AI agent'}
    </span>
  );
}

interface Draft { id?: number; kind: BrainKind; title: string; body: string; scriptId: string }

function NoteEditor({ draft, scripts, busy, onChange, onSave, onClose }: {
  draft: Draft;
  scripts: UserScript[];
  busy: boolean;
  onChange: (d: Draft) => void;
  onSave: () => void;
  onClose: () => void;
}) {
  return (
    <Modal open onClose={onClose} maxWidth="max-w-2xl">
      <h3 className="text-sm font-semibold text-white">{draft.id ? 'Change the note' : 'New note'}</h3>
      <div className="mt-4 grid grid-cols-2 gap-2">
        {BRAIN_KINDS.map((k) => (
          <button
            key={k}
            type="button"
            onClick={() => onChange({ ...draft, kind: k })}
            data-testid={`brain-kind-${k}`}
            className={cls(
              'rounded-xl border px-3 py-2 text-left transition',
              draft.kind === k ? 'border-krypt-accent/60 bg-krypt-accent/10' : 'border-krypt-border hover:border-white/20',
            )}
          >
            <div className="text-xs font-medium text-white">{KINDS[k].label}</div>
            <div className="mt-0.5 text-[11px] leading-snug text-krypt-muted">{KINDS[k].description}</div>
          </button>
        ))}
      </div>
      <label className="krypt-label mt-4" htmlFor="brain-title">In one line</label>
      <input
        id="brain-title"
        className="krypt-input"
        value={draft.title}
        maxLength={BRAIN_TITLE_MAX}
        placeholder="e.g. Buying the favorite in the last minute lost money on BNB"
        onChange={(e) => onChange({ ...draft, title: e.target.value })}
        autoFocus
      />
      <label className="krypt-label mt-3" htmlFor="brain-body">
        What was tested, on what data and dates, and what came out
      </label>
      <textarea
        id="brain-body"
        className="krypt-input min-h-[160px] resize-y text-xs leading-relaxed"
        value={draft.body}
        maxLength={BRAIN_BODY_MAX}
        onChange={(e) => onChange({ ...draft, body: e.target.value })}
      />
      <div className="mt-1 flex items-center justify-between text-[11px] text-krypt-dim">
        <span>Never put a key or a password here: every connected AI reads these notes.</span>
        <span className="font-mono">{draft.body.length} / {BRAIN_BODY_MAX}</span>
      </div>
      {scripts.length > 0 && (
        <>
          <label className="krypt-label mt-3" htmlFor="brain-script">About a strategy</label>
          <select
            id="brain-script"
            className="krypt-input"
            value={draft.scriptId}
            onChange={(e) => onChange({ ...draft, scriptId: e.target.value })}
          >
            <option value="">None in particular</option>
            {scripts.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select>
        </>
      )}
      <div className="mt-5 flex justify-end gap-2">
        <button type="button" onClick={onClose} className="krypt-btn-default">Cancel</button>
        <button
          type="button"
          onClick={onSave}
          disabled={busy || draft.title.trim().length < 3}
          className="krypt-btn-primary"
          data-testid="brain-save"
        >
          Save the note
        </button>
      </div>
    </Modal>
  );
}

function NoteRow({ note, scriptName, onPin, onEdit, onDelete }: {
  note: BrainNote;
  scriptName: string | null;
  onPin: () => void;
  onEdit: () => void;
  onDelete: () => void;
}) {
  const [open, setOpen] = useState(false);
  const long = note.body.length > 420 || note.body.split('\n').length > 5;
  return (
    <li className="px-4 py-3" data-testid="brain-note">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className={cls('rounded-full px-2 py-0.5 text-[11px] font-medium', KINDS[note.kind].chip)}>
              {KINDS[note.kind].label}
            </span>
            {note.pinned && (
              <span className="inline-flex items-center gap-1 text-[11px] text-krypt-warn">
                <Pin className="h-3 w-3" />
                Pinned
              </span>
            )}
            <span className="text-sm font-medium text-white">{note.title}</span>
          </div>
          {note.body && (
            <p className={cls('mt-1.5 whitespace-pre-wrap text-xs leading-relaxed text-white/75', !open && long && 'line-clamp-4')}>
              {note.body}
            </p>
          )}
          <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-krypt-dim">
            <Author who={note.who} name={note.whoName} />
            <span>{ago(note.updatedAt)}</span>
            {scriptName && <span>About {scriptName}</span>}
            {long && (
              <button type="button" onClick={() => setOpen((v) => !v)} className="text-krypt-accent hover:underline">
                {open ? 'Show less' : 'Show all'}
              </button>
            )}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-1 text-krypt-muted">
          <button
            type="button"
            onClick={onPin}
            title={note.pinned ? 'Unpin' : 'Pin: you and every AI read pinned notes first'}
            aria-label={note.pinned ? 'Unpin' : 'Pin this note'}
            className="rounded-md p-1.5 hover:bg-white/[0.06] hover:text-white"
          >
            {note.pinned ? <PinOff className="h-3.5 w-3.5" /> : <Pin className="h-3.5 w-3.5" />}
          </button>
          <button
            type="button"
            onClick={onEdit}
            title="Change"
            aria-label="Change this note"
            className="rounded-md p-1.5 hover:bg-white/[0.06] hover:text-white"
          >
            <Pencil className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={onDelete}
            title="Delete"
            aria-label="Delete this note"
            className="rounded-md p-1.5 hover:bg-krypt-loss/10 hover:text-krypt-loss"
          >
            <Trash2 className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    </li>
  );
}

function Tests({ tests }: { tests: BrainTest[] }) {
  if (tests.length === 0) {
    return (
      <Empty
        title="No strategy tests yet"
        description="Every test of a strategy, yours or an AI’s, is listed here by itself with its verdict. Run one on the Strategies page."
      />
    );
  }
  return (
    <div className="krypt-flat overflow-x-auto">
      <table className="krypt-table">
        <thead>
          <tr>
            <th>When</th>
            <th>Strategy</th>
            <th>By</th>
            <th>Tested on</th>
            <th>Verdict</th>
            <th className="text-right">Orders</th>
            <th className="text-right">Per contract</th>
            <th className="text-right">Likely range</th>
            <th className="text-right">Versions tried</th>
          </tr>
        </thead>
        <tbody>
          {tests.map((t) => (
            <tr key={t.id} data-testid="brain-test">
              <td className="whitespace-nowrap text-krypt-muted">{ago(t.at)}</td>
              <td>
                <span className="text-white">{t.scriptName ?? 'Not saved'}</span>
                {t.heldBack && <span className="ml-2 whitespace-nowrap rounded-full bg-white/[0.06] px-1.5 py-0.5 text-[10px] text-krypt-muted">held-back check</span>}
                {t.runs > 1 && <span className="ml-2 text-[11px] text-krypt-dim">run {t.runs} times</span>}
              </td>
              <td className="whitespace-nowrap text-krypt-muted"><Author who={t.who} name={t.whoName} /></td>
              <td className="text-krypt-muted">{(t.dataKind && DATA[t.dataKind]?.label) || '—'}</td>
              <td className={cls(
                'whitespace-nowrap',
                t.verdict === 'profitable' ? 'text-krypt-win' : t.verdict === 'losing' ? 'text-krypt-loss' : 'text-white',
              )}
              >
                {/* The engine's own title for a loss inside the data's error; the screen decides nothing. */}
                {t.lostButClose ? 'Lost money in this test, but too close to call' : verdictTitle(t.verdict)}
              </td>
              <td className="text-right font-mono">{t.orders}</td>
              <td className="text-right font-mono">{t.orders > 0 ? cents(t.evCents) : '—'}</td>
              <td className="whitespace-nowrap text-right font-mono text-krypt-muted">
                {t.lowCents == null || t.highCents == null ? '—' : `${cents(t.lowCents)} to ${cents(t.highCents)}`}
              </td>
              <td className="text-right font-mono text-krypt-muted">{t.tries ?? '—'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function BrainPage({ onNav }: { onNav: (p: PageId) => void }) {
  const { config, refresh } = useApp();
  const toast = useToast();
  const [data, setData] = useState<BrainData | null>(null);
  const [down, setDown] = useState(false);
  const [tab, setTab] = useState<Tab>('all');
  const [query, setQuery] = useState('');
  const [scripts, setScripts] = useState<UserScript[]>([]);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);
  const [doomed, setDoomed] = useState<BrainNote | null>(null);
  const asked = useRef('');

  const load = useCallback(async (q: string): Promise<void> => {
    asked.current = q;
    try {
      const d = await window.krypt.brain.list(q.trim() ? { query: q.trim() } : undefined);
      if (asked.current !== q) return;          // an older answer, after a newer question
      setDown(d === null);
      if (d) setData(d);
    } catch {
      setDown(true);
    }
  }, []);

  // Typing waits a moment; an AI's new note shows up by itself while the page is open.
  useEffect(() => {
    const first = setTimeout(() => void load(query), query ? 250 : 0);
    const again = setInterval(() => void load(query), 15_000);
    return () => { clearTimeout(first); clearInterval(again); };
  }, [load, query]);

  useEffect(() => {
    window.krypt.scripts.list().then((r) => setScripts(r?.scripts ?? [])).catch(() => {});
  }, []);

  const names = useMemo(() => new Map(scripts.map((s) => [s.id, s.name])), [scripts]);
  const notes = useMemo(
    () => (data?.notes ?? []).filter((n) => tab === 'all' || tab === 'tests' || n.kind === tab),
    [data, tab],
  );
  const total = BRAIN_KINDS.reduce((n, k) => n + (data?.counts.notes[k] ?? 0), 0);
  const aisOn = config?.mcpBrain !== false;

  const save = async (): Promise<void> => {
    if (!draft) return;
    setBusy(true);
    try {
      await window.krypt.brain.save({
        id: draft.id, kind: draft.kind, title: draft.title, body: draft.body,
        scriptId: draft.scriptId || null,
      });
      setDraft(null);
      toast.success('Note saved.');
      await load(query);
    } catch (e) {
      toast.error(userMessage(e));
    } finally {
      setBusy(false);
    }
  };

  const pin = async (n: BrainNote): Promise<void> => {
    try {
      await window.krypt.brain.pin(n.id, !n.pinned);
      await load(query);
    } catch (e) {
      toast.error(userMessage(e));
    }
  };

  const remove = async (): Promise<void> => {
    if (!doomed) return;
    const n = doomed;
    setDoomed(null);
    try {
      await window.krypt.brain.delete(n.id);
      await load(query);
    } catch (e) {
      toast.error(userMessage(e));
    }
  };

  const setAis = async (on: boolean): Promise<void> => {
    try {
      await window.krypt.config.update({ mcpBrain: on });
      await refresh.state();
    } catch (e) {
      toast.error(userMessage(e));
      await refresh.state().catch(() => {});
    }
  };

  const fresh = (): void => setDraft({
    kind: tab === 'all' || tab === 'tests' ? 'lesson' : tab, title: '', body: '', scriptId: '',
  });

  const tabs: { id: Tab; label: string; n: number }[] = [
    { id: 'all', label: 'All notes', n: total },
    ...BRAIN_KINDS.map((k) => ({ id: k as Tab, label: KINDS[k].label, n: data?.counts.notes[k] ?? 0 })),
    { id: 'tests', label: 'Tests', n: data?.counts.tests ?? 0 },
  ];

  return (
    <Page
      title="Brain"
      subtitle="What you and your AIs have learned about making strategies here: research, what does not work, lessons and best practices. Every AI you connect reads it before it starts and adds what its tests show, so the next chat does not begin from nothing."
      actions={(
        <button type="button" onClick={fresh} className="krypt-btn-primary inline-flex items-center gap-2" data-testid="brain-new">
          <Plus className="h-4 w-4" />
          New note
        </button>
      )}
    >
      <Card className="mb-4">
        <div className="flex items-start gap-4">
          <div className="grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-krypt-accent/10 text-krypt-accent">
            <BrainIcon className="h-5 w-5" />
          </div>
          <div className="min-w-0 flex-1">
            <div className="text-sm text-white">Your AIs use the Brain</div>
            <p className="mt-0.5 max-w-3xl text-xs text-krypt-muted">
              A connected AI reads these notes and adds its own. It can change only what it wrote, and it cannot delete or pin. A note is text: it changes no rule, limit or setting. After switching this, restart the AI app so it sees the change.
            </p>
          </div>
          <Switch checked={aisOn} onChange={(v) => void setAis(v)} ariaLabel="Your AIs use the Brain" />
        </div>
      </Card>

      <div className="mb-3 flex flex-wrap items-center gap-2">
        <div className="flex flex-wrap gap-1">
          {tabs.map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setTab(t.id)}
              data-testid={`brain-tab-${t.id}`}
              className={cls(
                'rounded-lg px-3 py-1.5 text-xs transition',
                tab === t.id ? 'bg-white/[0.08] text-white' : 'text-krypt-muted hover:text-white',
              )}
            >
              {t.label}
              <span className="ml-1.5 font-mono text-[11px] text-krypt-dim">{t.n}</span>
            </button>
          ))}
        </div>
        {tab !== 'tests' && (
          <div className="relative ml-auto w-64">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-krypt-dim" />
            <input
              className="krypt-input pl-9 text-xs"
              value={query}
              placeholder="Search the notes"
              aria-label="Search the notes"
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>
        )}
      </div>

      {tab !== 'all' && tab !== 'tests' && (
        <p className="mb-3 text-xs text-krypt-muted">{KINDS[tab].description}</p>
      )}
      {tab === 'tests' && (
        <p className="mb-3 max-w-3xl text-xs text-krypt-muted">
          The app writes this list by itself after every strategy test, yours and your AIs’. Each line is one version of a strategy on one set of data. A verdict was made on the data of that day: run the test again before you rely on it.
        </p>
      )}

      {down && !data ? (
        <Empty title="The engine is not running" description="Start it to read the Brain. Nothing is lost: the notes are saved on this computer." />
      ) : tab === 'tests' ? (
        <Tests tests={data?.tests ?? []} />
      ) : notes.length > 0 ? (
        <ul className="krypt-flat divide-y divide-krypt-border">
          {notes.map((n) => (
            <NoteRow
              key={n.id}
              note={n}
              scriptName={n.scriptId ? names.get(n.scriptId) ?? null : null}
              onPin={() => void pin(n)}
              onEdit={() => setDraft({ id: n.id, kind: n.kind, title: n.title, body: n.body, scriptId: n.scriptId ?? '' })}
              onDelete={() => setDoomed(n)}
            />
          ))}
        </ul>
      ) : query.trim() ? (
        <Empty title="No note has those words" description="Try fewer words, or another tab." />
      ) : total === 0 ? (
        <Empty
          title="Nothing written down yet"
          description="Write down what you find, or connect an AI and ask it to research a strategy: it reads the Brain first and saves what its tests show. Its next chat, and your next AI, start from here."
          action={(
            <div className="flex justify-center gap-2">
              <button type="button" onClick={fresh} className="krypt-btn-primary">Write the first note</button>
              <button type="button" onClick={() => onNav('aiAgents')} className="krypt-btn-default">Connect an AI</button>
            </div>
          )}
        />
      ) : (
        <Empty title="No notes of this kind yet" action={<button type="button" onClick={fresh} className="krypt-btn-default">New note</button>} />
      )}

      {draft && (
        <NoteEditor
          draft={draft}
          scripts={scripts}
          busy={busy}
          onChange={setDraft}
          onSave={() => void save()}
          onClose={() => setDraft(null)}
        />
      )}
      <ConfirmDialog
        open={doomed !== null}
        title="Delete this note?"
        body={doomed ? `“${doomed.title}” is removed for you and for every AI. This cannot be undone.` : ''}
        confirmLabel="Delete"
        danger
        onConfirm={() => void remove()}
        onClose={() => setDoomed(null)}
      />
    </Page>
  );
}
