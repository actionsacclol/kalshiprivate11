import { Suspense, lazy, useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, ArrowLeft, Bot, FlaskConical, Plus, ShieldAlert, ShieldCheck, Trash2 } from 'lucide-react';
import type { ScriptApiDocs, ScriptBacktest, ScriptExample, UserScript } from '@shared/types';
import { DialogShell, Page } from '../components/common';
import { AiPack } from '../components/scripts/AiPack';
import { RunCard, Toggle } from '../components/scripts/RunCard';
import { ScriptDocs } from '../components/scripts/ScriptDocs';
import { ScriptTest, has } from '../components/scripts/ScriptTest';
import { StrategyList } from '../components/scripts/StrategyList';
import { useApp } from '../state/AppStateProvider';
import { useToast } from '../state/ToastProvider';
import { cls } from '../utils/format';
import { backtestEvent, publishActivity } from '../state/activity';
import { userMessage } from '../utils/errors';

const ScriptEditor = lazy(() =>
  import('../components/ScriptEditor').then((m) => ({ default: m.ScriptEditor })));

const NEW_SCRIPT_TEMPLATE = `# krypt-script v1
# name: My Strategy
# description: Describe what this strategy does.

def decide(ctx):
    ml = ctx["minsLeft"]
    if ml is None or ml > 3.0:
        return None
    fav = ctx["favorite"]
    if fav not in ("up", "down"):
        return None
    ask = ctx["upAsk"] if fav == "up" else ctx["downAsk"]
    if ask is None:
        return None  # no real order book this tick - never trade a phantom quote
    if 0.80 <= ask <= 0.95:
        return {"side": fav, "price": "ask", "reason": "late favorite"}
    return None
`;

const BT_WINDOWS = [7, 14, 30, 60];

type PanelTab = 'backtest' | 'log' | 'docs';

/** The Strategies page: every strategy is a script. It opens on a list (yours, then
 *  starter examples); one of them open is the editor with its test underneath. */
export function ScriptsPage() {
  const { config, backend } = useApp();
  const toast = useToast();
  const [scripts, setScripts] = useState<UserScript[]>([]);
  const [selId, setSelId] = useState<string | null>(null);
  const [code, setCode] = useState('');
  const [dirty, setDirty] = useState(false);
  const [errors, setErrors] = useState<string[]>([]);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [tab, setTab] = useState<PanelTab>('backtest');
  const [btDays, setBtDays] = useState(30);
  const [btRes, setBtRes] = useState<ScriptBacktest | null>(null);
  // The same script on the held-back part of the data, asked for on its own.
  const [btHeld, setBtHeld] = useState<ScriptBacktest | null>(null);
  const [logs, setLogs] = useState<Record<string, string[]>>({});
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [trustModal, setTrustModal] = useState(false);
  const [showPack, setShowPack] = useState(false);
  const [docs, setDocs] = useState<ScriptApiDocs | null>(null);
  const codeRef = useRef(code);
  codeRef.current = code;

  const sel = useMemo(
    () => scripts.find((s) => s.id === selId) ?? null,
    [scripts, selId],
  );

  const refresh = async () => {
    try {
      const r = await window.krypt.scripts.list();
      setScripts(r.scripts);
    } catch {
      /* backend not up yet */
    }
  };

  // Again when the engine comes up: opened during a start, the page stayed empty.
  useEffect(() => {
    void refresh();
    window.krypt.scripts.docs().then(setDocs).catch(() => {});
  }, [backend.status]);

  // Backend push: auto-disables (script error / daily loss) + live log lines.
  useEffect(() => {
    const offStatus = window.krypt.scripts.onStatus((d) => {
      setScripts((cur) => cur.map((s) => (
        s.id === d.id ? { ...s, enabled: d.enabled, lastError: d.lastError ?? s.lastError } : s
      )));
      if (!d.enabled && d.lastError) toast.warn(`A strategy was switched off: ${d.lastError.slice(0, 140)}`);
    });
    const offLog = window.krypt.scripts.onLog((d) => {
      setLogs((cur) => {
        const next = [...(cur[d.id] ?? []), ...d.lines].slice(-200);
        return { ...cur, [d.id]: next };
      });
    });
    return () => { offStatus(); offLog(); };
  }, [toast]);

  const open = (s: UserScript) => {
    setSelId(s.id);
    setCode(s.code);
    setDirty(false);
    setErrors([]);
    setWarnings([]);
    setBtRes(null);
    setConfirmDelete(false);
    setTab('backtest');
  };

  const close = () => {
    if (dirty && !window.confirm('Go back without saving your changes?')) return;
    setSelId(null);
  };

  const save = async (): Promise<UserScript | null> => {
    if (!sel) return null;
    setBusy('save');
    try {
      const r = await window.krypt.scripts.save({ id: sel.id, code: codeRef.current });
      publishActivity(() => ({
        kind: 'script', op: 'saved', name: r.script?.name ?? sel.name, id: sel.id,
        ok: r.errors.length === 0, errors: r.errors.length, detail: null,
      }));
      setErrors(r.errors);
      setWarnings(r.warnings);
      setDirty(false);
      await refresh();
      if (r.errors.length) toast.warn('Saved, but the script does not validate — it was disabled.');
      else toast.success('Script saved.');
      return r.script;
    } catch (e: any) {
      toast.error(userMessage(e));
      return null;
    } finally {
      setBusy(null);
    }
  };

  const createScript = async (initialCode: string, name?: string): Promise<UserScript | null> => {
    setBusy('create');
    try {
      const r = await window.krypt.scripts.save({ code: initialCode, name });
      publishActivity(() => ({
        kind: 'script', op: 'created', name: r.script?.name ?? name ?? null, id: r.script?.id ?? null,
        ok: r.errors.length === 0, errors: r.errors.length, detail: null,
      }));
      await refresh();
      open(r.script);
      setErrors(r.errors);
      setWarnings(r.warnings);
      if (r.errors.length) toast.warn('Added, but it has mistakes. Fix them before you turn it on.');
      return r.script;
    } catch (e: any) {
      toast.error(userMessage(e));
      return null;
    } finally {
      setBusy(null);
    }
  };

  const fromExample = async (ex: ScriptExample) => {
    const s = await createScript(ex.code, ex.name);
    if (s && ex.group !== 'app') await runBacktest(s);
  };

  const validate = async () => {
    setBusy('validate');
    try {
      const r = await window.krypt.scripts.validate(codeRef.current, sel?.trusted);
      publishActivity(() => ({
        kind: 'script', op: 'validated', name: r.name || sel?.name || null, id: sel?.id ?? null,
        ok: r.ok, errors: r.errors.length, detail: null,
      }));
      setErrors(r.errors);
      setWarnings(r.warnings);
      if (r.ok) toast.success('Script is valid.');
    } catch (e: any) {
      toast.error(userMessage(e));
    } finally {
      setBusy(null);
    }
  };

  const runBacktest = async (script = sel) => {
    if (!script) return;
    setBusy('backtest');
    setTab('backtest');
    try {
      // Always test what's in the editor (saving first if dirty).
      if (dirty && script === sel) await save();
      const r = await window.krypt.scripts.backtest({ id: script.id, sinceDays: btDays });
      setBtRes(r);
      setBtHeld(null);
      // A script with no decide() has its trades in signalResult; the top level is empty.
      publishActivity(() => backtestEvent('script', script.name, btDays, r?.note && r.signalResult ? r.signalResult : r));
      if (!r) toast.error('Engine not running — start the backend first.');
    } catch (e: any) {
      toast.error(userMessage(e));
    } finally {
      setBusy(null);
    }
  };

  const runHeldBack = async () => {
    if (!sel) return;
    setBusy('heldback');
    try {
      // Of the code that was just tested. An edit since then is another
      // version: test it first, then check that one.
      if (dirty) {
        toast.info('Test your changes first, then check that version.');
        return;
      }
      const r = await window.krypt.scripts.backtest({ id: sel.id, sinceDays: btDays, heldBack: true });
      setBtHeld(r);
      if (!r) toast.error('Engine not running — start the backend first.');
    } catch (e: any) {
      toast.error(userMessage(e));
    } finally {
      setBusy(null);
    }
  };

  const setEnabled = async (s: UserScript, enabled: boolean) => {
    try {
      const r = await window.krypt.scripts.setEnabled(s.id, enabled);
      publishActivity(() => ({
        kind: 'script', op: r.script.enabled ? 'enabled' : 'disabled', name: r.script.name, id: s.id,
        ok: r.script.enabled === enabled, errors: null, detail: null,
      }));
      setScripts((cur) => cur.map((x) => (x.id === s.id ? r.script : x)));
      if (enabled && !config?.scriptsLiveEnabled) {
        toast.info('Turned on. Switch on “Run my strategies” to let it trade.');
      }
    } catch (e: any) {
      toast.error(userMessage(e));
    }
  };

  const applyTrusted = async (trusted: boolean) => {
    if (!sel) return;
    try {
      const r = await window.krypt.scripts.setTrusted(sel.id, trusted);
      setScripts((cur) => cur.map((x) => (x.id === sel.id ? r.script : x)));
      setTrustModal(false);
      toast.info(trusted
        ? 'Trusted mode ON. The script was disabled — re-enable it consciously.'
        : 'Back to sandboxed mode.');
    } catch (e: any) {
      toast.error(userMessage(e));
    }
  };

  const doDelete = async () => {
    if (!sel) return;
    try {
      await window.krypt.scripts.delete(sel.id);
      setSelId(null);
      await refresh();
      toast.success('Strategy deleted.');
    } catch (e: any) {
      toast.error(userMessage(e));
    }
  };

  const importPaste = async (pasted: string) => {
    if (await createScript(pasted)) setShowPack(false);
  };

  const selLogs = sel ? (logs[sel.id] ?? []) : [];

  return (
    <Page
      title="Strategies"
      subtitle="A strategy is a small script that decides when to buy. Start from an example, test it on past markets, then let it run on paper."
      actions={(
        <>
          <button onClick={() => setShowPack(true)} className="krypt-btn-default inline-flex items-center gap-2">
            <Bot className="h-4 w-4" /> Make one with AI
          </button>
          <button
            onClick={() => void createScript(NEW_SCRIPT_TEMPLATE)}
            disabled={busy !== null}
            className="krypt-btn-default inline-flex items-center gap-2"
          >
            <Plus className="h-4 w-4" /> Blank script
          </button>
        </>
      )}
    >
      {!sel ? (
        <>
          <RunCard config={config} />
          <StrategyList
            scripts={scripts}
            examples={docs?.examples ?? null}
            busy={busy !== null}
            onOpen={(id) => { const s = scripts.find((x) => x.id === id); if (s) open(s); }}
            onEnable={(s, on) => void setEnabled(s, on)}
            onUse={(ex) => void fromExample(ex)}
          />
        </>
      ) : (
        <div className="flex min-w-0 flex-col gap-3">
          <button onClick={close} className="inline-flex items-center gap-1.5 self-start text-xs text-krypt-muted hover:text-white">
            <ArrowLeft className="h-3.5 w-3.5" /> All strategies
          </button>
          <div className="flex flex-wrap items-center gap-2">
            <div className="mr-auto min-w-0">
              <div className="truncate text-sm font-semibold text-white">
                {sel.name}{dirty && <span className="text-krypt-warn"> •</span>}
              </div>
              {sel.description && (
                <div className="truncate text-xs text-krypt-dim">{sel.description}</div>
              )}
            </div>
            <div className="flex items-center gap-1.5 text-xs text-krypt-muted">
              <Toggle label={sel.name} checked={sel.enabled} onChange={(v) => void setEnabled(sel, v)} />
              {!sel.enabled ? 'Off' : config?.scriptsLiveEnabled ? 'On' : 'On, but “Run my strategies” is off'}
            </div>
            <button
              onClick={() => (sel.trusted ? void applyTrusted(false) : setTrustModal(true))}
              className={cls(
                'inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs transition-colors',
                sel.trusted
                  ? 'border-krypt-warn/50 bg-krypt-warn/10 text-krypt-warn'
                  : 'border-krypt-border text-krypt-muted hover:text-white',
              )}
              title={sel.trusted ? 'Full Python — click to return to the sandbox' : 'Sandboxed — click to unlock full Python (dangerous)'}
            >
              {sel.trusted ? <ShieldAlert className="h-3.5 w-3.5" /> : <ShieldCheck className="h-3.5 w-3.5" />}
              {sel.trusted ? 'Trusted' : 'Sandboxed'}
            </button>
            <button onClick={() => void validate()} disabled={busy !== null} className="krypt-btn-default text-xs">
              Validate
            </button>
            <button onClick={() => void save()} disabled={busy !== null || !dirty} className="krypt-btn-primary text-xs">
              {busy === 'save' ? 'Saving…' : 'Save'}
            </button>
            {confirmDelete ? (
              <button onClick={() => void doDelete()} className="inline-flex items-center gap-1 rounded-md border border-krypt-loss/60 bg-krypt-loss/10 px-2.5 py-1.5 text-xs text-krypt-loss">
                <Trash2 className="h-3.5 w-3.5" /> Confirm delete
              </button>
            ) : (
              <button onClick={() => setConfirmDelete(true)} className="rounded-md border border-krypt-border p-1.5 text-krypt-dim hover:text-krypt-loss" title="Delete script">
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          {config?.accountMode === 'live' && config.scriptsPaperMode && has(code, 'decide_signal') && (
            <div className="rounded-lg border border-krypt-warn/40 bg-krypt-warn/10 px-3 py-2 text-xs text-krypt-warn">
              Paper mode cannot follow big trades in a Live account, so that part waits. Switch the app to Paper to practice it.
            </div>
          )}
          {sel.lastError && (
            <div className="flex items-start gap-2 rounded-lg border border-krypt-loss/40 bg-krypt-loss/10 px-3 py-2 text-xs text-krypt-loss">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span className="min-w-0 break-words">Last error: {sel.lastError}</span>
            </div>
          )}
          {errors.map((e, i) => (
            <div key={i} className="rounded-lg border border-krypt-loss/40 bg-krypt-loss/10 px-3 py-1.5 text-xs text-krypt-loss">{e}</div>
          ))}
          {warnings.map((w, i) => (
            <div key={i} className="rounded-lg border border-krypt-warn/40 bg-krypt-warn/10 px-3 py-1.5 text-xs text-krypt-warn">{w}</div>
          ))}

          <div className="h-[300px]">
            <Suspense fallback={<div className="grid h-full place-items-center text-xs text-krypt-dim">Loading editor…</div>}>
              <ScriptEditor
                value={code}
                onChange={(c) => { setCode(c); setDirty(true); }}
              />
            </Suspense>
          </div>

          {/* panel tabs */}
          <div className="flex items-center gap-1.5">
            {(['backtest', 'log', 'docs'] as PanelTab[]).map((t) => (
              <button
                key={t}
                onClick={() => setTab(t)}
                className={cls(
                  'rounded-md px-3 py-1.5 text-xs transition-colors',
                  tab === t ? 'bg-white/[0.08] text-white' : 'text-krypt-muted hover:text-white',
                )}
              >
                {t === 'backtest' ? 'Test'
                  : t === 'log' ? `Log${selLogs.length ? ` (${selLogs.length})` : ''}`
                    : 'What a script can use'}
              </button>
            ))}
            {tab === 'backtest' && (
              <div className="ml-auto flex items-center gap-1.5">
                {BT_WINDOWS.map((d) => (
                  <button
                    key={d}
                    onClick={() => setBtDays(d)}
                    className={cls(
                      'rounded px-2 py-1 text-xs',
                      btDays === d ? 'bg-krypt-accent/20 text-krypt-accent' : 'text-krypt-dim hover:text-white',
                    )}
                  >
                    {d}d
                  </button>
                ))}
                <button
                  onClick={() => void runBacktest()}
                  disabled={busy !== null}
                  className="inline-flex items-center gap-1.5 rounded-md border border-krypt-accent/40 bg-krypt-accent/10 px-3 py-1.5 text-xs text-krypt-accent hover:bg-krypt-accent/20 disabled:opacity-50"
                >
                  <FlaskConical className="h-3.5 w-3.5" />
                  {busy === 'backtest' ? 'Testing…' : 'Test it'}
                </button>
              </div>
            )}
          </div>

          {tab === 'backtest' && (
            <ScriptTest
              res={btRes} busy={busy === 'backtest'} code={code} days={btDays}
              config={() => config ?? {}} onDownloaded={() => void runBacktest()}
              held={btHeld} heldBusy={busy === 'heldback'} onHeldBack={() => void runHeldBack()}
            />
          )}
          {tab === 'docs' && <ScriptDocs docs={docs} />}
          {tab === 'log' && (
            <div className="max-h-56 overflow-y-auto rounded-lg border border-krypt-border bg-krypt-void/50 p-3 font-mono text-xs leading-relaxed text-krypt-muted">
              {selLogs.length === 0
                ? <span className="text-krypt-dim">No log lines yet — call log("…") in your script; lines appear here while it runs live.</span>
                : selLogs.map((l, i) => <div key={i}>{l}</div>)}
            </div>
          )}
        </div>
      )}

      {/* ── trusted-mode scary modal ── */}
      {trustModal && sel && (
        <DialogShell onClose={() => setTrustModal(false)} maxWidth="max-w-md">
          <div>
            <div className="flex items-center gap-2 text-krypt-warn">
              <ShieldAlert className="h-5 w-5" />
              <h3 className="text-sm font-semibold">Unlock full Python for “{sel.name}”?</h3>
            </div>
            <div className="mt-3 space-y-2 text-xs leading-relaxed text-krypt-muted">
              <p>
                Trusted mode removes the sandbox <b className="text-white">entirely</b>. The script can then
                import anything, touch your files and network, and it runs inside the same process
                that holds your <b className="text-krypt-warn">decrypted Kalshi API key</b>. A malicious or
                AI-hallucinated script could place arbitrary orders or damage your system.
              </p>
              <p>
                The sandbox itself is a guardrail, not a guarantee — but trusted mode is
                <b className="text-white"> zero</b> guardrails. Only flip this for code you wrote or fully
                read and understood. Money rails (price/size/daily-loss caps) still apply.
              </p>
            </div>
            <div className="mt-4 flex justify-end gap-2">
              <button onClick={() => setTrustModal(false)} className="krypt-btn-default">Cancel</button>
              <button
                onClick={() => void applyTrusted(true)}
                className="rounded-md border border-krypt-warn/60 bg-krypt-warn/15 px-3 py-1.5 text-xs font-semibold text-krypt-warn"
              >
                I understand the risk — unlock
              </button>
            </div>
          </div>
        </DialogShell>
      )}

      {showPack && <AiPack busy={busy !== null} onCode={importPaste} onClose={() => setShowPack(false)} />}
    </Page>
  );
}
