import { useEffect, useState } from 'react';
import { ArrowLeft, Cpu, ExternalLink, KeyRound, Loader2, PlugZap, Power } from 'lucide-react';
import type { AiProvider, AiProviderCheck, AiStatus } from '@shared/market';
import { useApp } from '../state/AppStateProvider';
import { GlassButton } from './glass/GlassButton';
import { Badge, Callout, ChoiceCard } from './SetupSteps';
import {
  BUDGETS, LOCAL_HOWTO, MIN_CONTEXT, MISSIONS, PROVIDERS, buildQuickstartPatch, costLine,
  providerFromKey, startJob, startModel, type BudgetPreset,
} from '../utils/autopilotQuickstart';
import { fmtNum } from '../utils/format';
import { agentsOf, DEFAULT_AGENT_ID, type McpAgent } from '@shared/agents';
import { AgentPicker } from './agents/AgentPicker';
import { userMessage } from '../utils/errors';

/**
 * From nothing to a first Autopilot run, with no other app installed, in two
 * screens: get a key, start. Drawn inside a card, so it has no frame of its own.
 *
 * Nothing here writes a setting until Start. The AI key is the one exception,
 * and it is the user's own "Save and check": it goes to the encrypted store
 * through `aiSetKey` and nowhere else, never into a message or a log. The
 * settings go in ONE `config.update`, built by `buildQuickstartPatch`, which
 * can only say paper.
 */

const infoOf = (id: AiProvider) => PROVIDERS.find((p) => p.id === id)!;

/** Who to start with: the one whose key is saved already, else Google. */
function firstProvider(
  saved: AiStatus | null, picked: AiProvider | undefined, setUp: boolean, keyFirst: boolean,
): AiProvider {
  // `picked` alone proves nothing: a new settings file already names Claude.
  if (picked && (keyFirst || saved?.keys?.[picked] || (setUp && infoOf(picked).needs === 'local'))) return picked;
  return PROVIDERS.find((p) => saved?.keys?.[p.id])?.id ?? 'gemini';
}

/** An agent Autopilot can run as. A deleted or switched-off one would block
 *  every run, and with one agent left there is no picker to say so. */
function usableAgent(agents: McpAgent[], wanted: string | undefined): string {
  const on = agents.filter((a) => a.enabled);
  return (on.find((a) => a.id === wanted) ?? on.find((a) => a.id === DEFAULT_AGENT_ID) ?? on[0])?.id ?? DEFAULT_AGENT_ID;
}

export function AutopilotQuickstart({
  onDone, onBack, startAt,
}: {
  /** Autopilot is on and its first run was asked for. */
  onDone: () => void;
  onBack: () => void;
  /** 'key': open on the key, for the AI picked in Settings, saved key or not. */
  startAt?: 'key';
}) {
  const { config, refresh } = useApp();
  const [screen, setScreen] = useState<'loading' | 'key' | 'list' | 'start'>('loading');
  const [provider, setProvider] = useState<AiProvider>('gemini');
  const [status, setStatus] = useState<AiStatus | null>(null);
  const [draft, setDraft] = useState('');
  const [switched, setSwitched] = useState(false);
  /** The provider whose key just failed its check: not offered as "saved". */
  const [badKey, setBadKey] = useState<AiProvider | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [check, setCheck] = useState<AiProviderCheck | null>(null);
  const [model, setModel] = useState<string | null>(null);
  const [first] = useState(() => startJob(config));
  const [missionId, setMissionId] = useState(first.missionId);
  const [budget, setBudget] = useState<BudgetPreset>(first.budget);
  const [pickedAgent, setPickedAgent] = useState<string | null>(null);

  const info = infoOf(provider);
  const agents = agentsOf(config);
  const agentId = pickedAgent ?? usableAgent(agents, config?.autopilotAgentId);
  const keySaved = (p: AiProvider): boolean => !!status?.keys?.[p] && badKey !== p;

  useEffect(() => {
    let alive = true;
    window.krypt.terminal.aiStatus().catch(() => null).then((s) => {
      if (!alive) return;
      const keyFirst = startAt === 'key';
      const p = firstProvider(s, config?.aiProvider, !!config?.autopilotEnabled || !!config?.autopilotMission, keyFirst);
      setStatus(s);
      setProvider(p);
      setScreen(!keyFirst && s?.keys?.[p] ? 'start' : 'key');
    });
    return () => { alive = false; };
    // Once, on opening: a later settings change must not move the user around.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const change = (p: AiProvider): void => {
    setProvider(p);
    // The last provider's answer and model mean nothing for this one.
    setCheck(null);
    setModel(null);
    setError(null);
  };

  const typed = (value: string): void => {
    setDraft(value);
    setError(null);
    const owner = providerFromKey(value);
    if (owner && owner !== provider) { change(owner); setSwitched(true); }
  };

  const choose = (p: AiProvider): void => {
    if (p !== provider) { change(p); setDraft(''); }
    setSwitched(false);
    setScreen(keySaved(p) ? 'start' : 'key');
  };

  /** Goes on when Autopilot could really run on this answer; else says why not. */
  const judge = (res: AiProviderCheck): void => {
    setCheck(res);
    const known = new Map((res.modelInfo ?? []).map((m) => [m.id, m]));
    if (res.ok && res.tools !== false) {
      const wanted = startModel(config, provider);
      const used = known.get(wanted) ?? (res.modelInfo ?? []).find((m) => m.loaded && m.tools !== false);
      if (provider === 'lmstudio' && used?.context && used.context < MIN_CONTEXT) {
        setError(`This model was loaded with room for ${fmtNum(used.context)} tokens. Load it again with 16384 or more.`);
        return;
      }
    } else {
      // The key is good and only the model is not (an old one in Settings):
      // the user cannot fix that here, so take one that this key can use.
      const other = info.needs === 'key'
        ? (status?.models?.[provider] ?? []).find((m) => res.models?.includes(m) && m !== res.model && known.get(m)?.tools !== false)
        : undefined;
      if (!other) {
        if (info.needs === 'key') setBadKey(provider);
        setError(res.message);
        return;
      }
      setModel(other);
    }
    setBadKey((b) => (b === provider ? null : b));
    setDraft('');
    setSwitched(false);
    setScreen('start');
  };

  const saveAndCheck = async (): Promise<void> => {
    const key = draft.trim();
    if (busy || (info.needs === 'key' && !key)) return;
    setBusy(true);
    setError(null);
    try {
      if (info.needs === 'key') {
        await window.krypt.terminal.aiSetKey({ provider, key });
        setStatus((s) => (s ? { ...s, keys: { ...s.keys, [provider]: true } } : s));
        // Until the check says otherwise, "saved" does not mean "works".
        setBadKey(provider);
      }
      judge(await window.krypt.terminal.aiCheckProvider({ provider }));
    } catch (e) {
      // An error is shown on screen, so it must not carry the key along.
      const text = userMessage(e);
      setError(key ? text.split(key).join('...') : text);
    } finally {
      setBusy(false);
    }
  };

  const wantedModel = model ?? startModel(config, provider);
  const ownMission = config?.autopilotMission?.trim() ?? '';
  const mission = MISSIONS.find((m) => m.id === missionId);

  const start = async (): Promise<void> => {
    setBusy(true);
    setError(null);
    try {
      await window.krypt.config.update(buildQuickstartPatch({
        provider, model: wantedModel, mission: mission?.prompt ?? ownMission, budget, agentId,
      }));
      // "Already running" is fine, and a new Autopilot starts by itself within
      // 30 seconds. Anything else shows on the AI Agents page.
      void window.krypt.terminal.autopilotRunNow().catch(() => {});
      await refresh.state();
      onDone();
    } catch (e) {
      setError(userMessage(e));
      setBusy(false);
    }
  };

  const back = (to: () => void) => (
    <button type="button" onClick={to} disabled={busy} className="krypt-btn-ghost">
      <ArrowLeft className="h-4 w-4" /> Back
    </button>
  );
  const openPage = (): void => { void window.krypt.app.openExternal(info.getUrl); };
  const failed = error && <div className="mt-3"><Callout tone="error" testId="ai-check-result">{error}</Callout></div>;

  if (screen === 'loading') {
    return <p className="text-sm text-krypt-muted" data-testid="autopilot-quickstart">Checking...</p>;
  }

  if (screen === 'list') {
    return (
      <div data-testid="autopilot-quickstart">
        <div className="grid gap-2 sm:grid-cols-2">
          {PROVIDERS.map((p) => (
            <ChoiceCard
              key={p.id} testId={`provider-${p.id}`}
              selected={provider === p.id} onClick={() => choose(p.id)}
              title={<span className="inline-flex items-center gap-1.5">{p.needs === 'local' && <Cpu className="h-3.5 w-3.5" />}{p.name}</span>}
              badge={p.needs === 'local' ? <Badge>Free</Badge> : (keySaved(p.id) ? <Badge>Key saved</Badge> : <Badge tone="muted">Needs key</Badge>)}
            >
              {p.blurb}
            </ChoiceCard>
          ))}
        </div>
        <div className="mt-4">{back(() => setScreen('key'))}</div>
      </div>
    );
  }

  if (screen === 'key') {
    const hasText = !!draft.trim();
    const local = info.needs === 'local';
    return (
      <div data-testid="autopilot-quickstart">
        <h3 className="text-base font-semibold text-white">{info.title}</h3>
        {info.note && <p className="mt-1 text-xs text-krypt-muted">{info.note}</p>}
        {switched && <p className="mt-1 text-xs text-krypt-accent" role="status">{info.switched}</p>}
        <ol className="mt-3 list-decimal space-y-1 pl-5 text-sm text-white/90">
          {local && (LOCAL_HOWTO[provider] ?? []).map((s) => <li key={s}>{s}</li>)}
          {provider === 'gemini' && (
            <>
              <li>Press the button below and sign in with a Google account.</li>
              <li>Press Create API key and copy the key.</li>
              <li>Paste it here.</li>
            </>
          )}
          {!local && provider !== 'gemini' && (
            <>
              <li>Press the button below and sign in.</li>
              <li>Make a new key and copy it.</li>
              <li>Paste it here.</li>
            </>
          )}
        </ol>
        {local ? (
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <GlassButton variant="primary" disabled={busy} onClick={() => void saveAndCheck()} data-testid="ai-check">
              {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <PlugZap className="h-4 w-4" />} Check
            </GlassButton>
            <button type="button" className="krypt-btn-ghost" onClick={openPage}>
              <ExternalLink className="h-4 w-4" /> {info.getLabel}
            </button>
          </div>
        ) : (
          <form className="mt-3 space-y-3" onSubmit={(e) => { e.preventDefault(); void saveAndCheck(); }}>
            <GlassButton type="button" variant={hasText ? 'default' : 'primary'} onClick={openPage}>
              <ExternalLink className="h-4 w-4" />
              {provider === 'gemini' ? "Open Google's key page" : 'Open the key page'}
            </GlassButton>
            <div className="flex gap-2">
              <input
                data-testid="ai-key-input"
                type="password"
                value={draft}
                autoComplete="off"
                spellCheck={false}
                disabled={busy}
                aria-label="Paste your key here"
                placeholder="Paste your key here"
                onChange={(e) => typed(e.target.value)}
                className="krypt-input min-w-0 flex-1 font-mono"
              />
              <GlassButton type="submit" variant={hasText ? 'primary' : 'default'} disabled={busy || !hasText} data-testid="ai-key-save">
                {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <KeyRound className="h-4 w-4" />} Save and check
              </GlassButton>
            </div>
            <p className="text-xs text-krypt-dim">The key stays encrypted on this computer.</p>
          </form>
        )}
        {busy && <p className="mt-2 text-xs text-krypt-muted" role="status">{local ? 'Checking...' : 'Checking the key...'}</p>}
        {failed}
        <div className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-2">
          {back(onBack)}
          {keySaved(provider) && (
            <button type="button" className="text-xs text-krypt-accent hover:underline" onClick={() => setScreen('start')} data-testid="qs-use-saved">
              Use the saved key
            </button>
          )}
          <button type="button" disabled={busy} className="text-xs text-krypt-accent hover:underline" onClick={() => { setError(null); setScreen('list'); }} data-testid="qs-other-provider">
            {provider === 'gemini' ? 'Use Claude, OpenAI, OpenRouter or a model on this computer' : 'Use another AI'}
          </button>
        </div>
      </div>
    );
  }

  const tools = new Map((check?.modelInfo ?? []).map((m) => [m.id, m.tools]));
  const listed = check?.models?.length ? check.models : (status?.models?.[provider] ?? []);
  const models = [...new Set([...(wantedModel ? [wantedModel] : []), ...listed.slice(0, 60)])];
  return (
    <div data-testid="autopilot-quickstart">
      <h3 className="text-base font-semibold text-white">Ready to start</h3>
      <p className="mt-2 text-sm text-white/90">
        Up to {budget.maxRunsPerDay} times a day, {info.name} reads a few markets, writes forecasts and may place practice orders.
      </p>
      <p className="mt-1 text-sm text-white/90">Krypt Trader must stay open.</p>
      {config?.autopilotAgentId && agentId !== config.autopilotAgentId && pickedAgent === null && (
        <p className="mt-1 text-sm text-krypt-warn" data-testid="qs-agent-changed">
          It will run as {agents.find((a) => a.id === agentId)?.name}, because its own agent is switched off or gone.
        </p>
      )}
      <details className="mt-3 text-xs text-krypt-muted" data-testid="qs-change">
        <summary className="cursor-pointer select-none transition-colors hover:text-white">Change</summary>
        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <label className="block">
            <span className="krypt-label">Job</span>
            <select value={missionId} onChange={(e) => setMissionId(e.target.value)} className="krypt-input" data-testid="qs-job">
              {ownMission && !MISSIONS.some((m) => m.prompt === ownMission) && <option value="own">Your own</option>}
              {MISSIONS.map((m) => <option key={m.id} value={m.id}>{m.title}</option>)}
            </select>
            {mission && <span className="krypt-help block">{mission.blurb}</span>}
          </label>
          <label className="block">
            <span className="krypt-label">How much it works</span>
            <select
              value={budget.id} className="krypt-input" data-testid="qs-budget"
              onChange={(e) => setBudget([...BUDGETS, first.budget].find((b) => b.id === e.target.value)!)}
            >
              {first.budget.id === 'own' && <option value="own">Your own</option>}
              {BUDGETS.map((b) => <option key={b.id} value={b.id}>{b.label}</option>)}
            </select>
            <span className="krypt-help block">{budget.blurb}</span>
          </label>
          <label className="block">
            <span className="krypt-label">Model</span>
            <select value={wantedModel} onChange={(e) => setModel(e.target.value)} className="krypt-input" data-testid="qs-model">
              {/* Claude has no "whatever the engine takes": that is its dearest model. */}
              {provider !== 'anthropic' && (
                <option value="">
                  {provider === 'lmstudio' ? 'Whichever model LM Studio has loaded'
                    : `Recommended: ${status?.models?.[provider]?.[0] ?? 'provider default'}`}
                </option>
              )}
              {models.map((m) => (
                <option key={m} value={m} disabled={tools.get(m) === false}>
                  {m}{tools.get(m) === false ? ' (cannot use tools)' : ''}
                </option>
              ))}
            </select>
          </label>
          {agents.length > 1 && (
            <AgentPicker agents={agents} value={agentId} onChange={setPickedAgent} testId="qs-agent" label="Run as" />
          )}
        </div>
      </details>
      {config?.mcpTradeMode === 'live' && (
        <div className="mt-3">
          <Callout tone="warn" testId="qs-live-warning">
            Agent trading is LIVE now. Starting this puts every agent back on practice money.
          </Callout>
        </div>
      )}
      {failed}
      <p className="mt-4 text-xs text-krypt-muted" data-testid="qs-cost">
        {costLine({ provider, model: wantedModel, budget, prices: status?.prices })}
      </p>
      <div className="mt-2 flex flex-wrap items-center gap-3">
        <GlassButton variant="primary" disabled={busy} onClick={() => void start()} data-testid="qs-turn-on">
          {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Power className="h-4 w-4" />} Start
        </GlassButton>
        {back(() => { setError(null); setScreen('key'); })}
      </div>
    </div>
  );
}
