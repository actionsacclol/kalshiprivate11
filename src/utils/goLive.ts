import type { CredentialsStatusAll, TraderConfig } from '@shared/types';
import type { AgentPaperSummary, ForecastScoreboard, PaperBook } from '@shared/market';
import { agentsOf, type McpAgent } from '@shared/agents';

/**
 * The "Go live" checklist, as pure functions.
 *
 * Putting an agent on real money used to take three actions in two places —
 * flip the environment in Settings, set trade mode to Live on this page, and
 * know that an approval queue exists — and each confirm described only its own
 * switch. So a user could arm agents in Paper with consent that named
 * "paper", switch the app to Live for an unrelated reason, and be live with
 * caps they never looked at. The checklist puts every precondition on one
 * screen with its REAL state, and everything that decides what gets written
 * lives here, where a test can pin it: the page only renders it.
 *
 * What it deliberately does NOT do: require a track record. The owner chose
 * not to gate on one. A weak or missing record is instead stated in plain
 * words and needs its own explicit acknowledgement — never hidden, softened,
 * or folded into the final button.
 */

type Cfg = Partial<TraderConfig> | null | undefined;

// ── Caps ────────────────────────────────────────────────────────────────────

export interface AgentCaps {
  mcpMaxOrderUsd: number;
  mcpDailySpendUsd: number;
  mcpMaxPositions: number;
  mcpDailyLossUsd: number;
}

export const CAP_KEYS = [
  'mcpMaxOrderUsd', 'mcpDailySpendUsd', 'mcpMaxPositions', 'mcpDailyLossUsd',
] as const satisfies readonly (keyof AgentCaps)[];

/** Small enough that a first week of mistakes is a lesson, not a loss: a
 *  model that is confidently wrong can spend at most $20 a day, and stops
 *  buying after losing $10. The shipped defaults ($25 / $100 / 10 / $50) are
 *  sized for someone who already trusts their agent. */
export const STARTER_CAPS: Readonly<AgentCaps> = Object.freeze({
  mcpMaxOrderUsd: 5,
  mcpDailySpendUsd: 20,
  mcpMaxPositions: 3,
  mcpDailyLossUsd: 10,
});

/** The backend's own defaults (python/config.py) — what a config without the
 *  key means, so the checklist shows the cap that is actually enforced. */
const CAP_DEFAULTS: Readonly<AgentCaps> = {
  mcpMaxOrderUsd: 25, mcpDailySpendUsd: 100, mcpMaxPositions: 10, mcpDailyLossUsd: 50,
};

export function currentCaps(c: Cfg): AgentCaps {
  return {
    mcpMaxOrderUsd: c?.mcpMaxOrderUsd ?? CAP_DEFAULTS.mcpMaxOrderUsd,
    mcpDailySpendUsd: c?.mcpDailySpendUsd ?? CAP_DEFAULTS.mcpDailySpendUsd,
    mcpMaxPositions: c?.mcpMaxPositions ?? CAP_DEFAULTS.mcpMaxPositions,
    mcpDailyLossUsd: c?.mcpDailyLossUsd ?? CAP_DEFAULTS.mcpDailyLossUsd,
  };
}

/** "Use starter caps": the four caps and nothing else. */
export function starterCapsPatch(): Partial<TraderConfig> {
  return { ...STARTER_CAPS };
}

/** Why these caps can't be written, or `null` when they can. Mirrors the
 *  backend's clamps (python/config.py) instead of trusting them: the backend
 *  would silently clamp a $0 cap up to $1, and a summary that said "$0/day"
 *  while $1/day was enforced is the kind of lie this screen exists to stop. */
export function capsProblem(caps: AgentCaps): string | null {
  const money = (v: number): boolean => Number.isFinite(v) && v >= 1;
  if (!money(caps.mcpMaxOrderUsd)) return 'Max per order must be at least $1.';
  if (!money(caps.mcpDailySpendUsd)) return 'Max spend per day must be at least $1.';
  if (!money(caps.mcpDailyLossUsd)) return 'Daily loss stop must be at least $1.';
  if (!Number.isInteger(caps.mcpMaxPositions) || caps.mcpMaxPositions < 1 || caps.mcpMaxPositions > 200) {
    return 'Max open positions must be a whole number from 1 to 200.';
  }
  return null;
}

// ── The agent's record ──────────────────────────────────────────────────────

export type RecordVerdict = 'unavailable' | 'none' | 'too-few' | 'no-edge' | 'worse' | 'beats';

export interface AgentRecord {
  verdict: RecordVerdict;
  /** Forecasts agents recorded (settled or not). `null` when the scoreboard
   *  doesn't break them out — never a 0 nobody counted. */
  forecasts: number | null;
  /** Settled markets an agent forecast that had a market price to beat. */
  settled: number;
  minScored: number;
  /** Brier skill vs the market on those, >0 = the agent's error was smaller. */
  skill: number | null;
  /** Paper realised + unrealised. `null` if a held side has no bid to mark at
   *  or the paper book isn't loaded — an unmarked position is not $0. */
  paperPnlUsd: number | null;
  tone: 'good' | 'warn' | 'bad';
  headline: string;
  /** Further weaknesses, each its own plain sentence. */
  notes: string[];
  /** Going live needs its own tick-box. Always true: a record of past
   *  markets, however good, is not a promise about the next ones. */
  needsAck: boolean;
}

const usd = (v: number): string => `$${Math.abs(v).toFixed(2)}`;

/**
 * The agent record from the scoreboard and the paper book.
 *
 * Thresholds are the scoreboard's own (forecast_ledger.py): fewer than
 * `minScored` (30) settled events with a tight quote is "too few"; the
 * market counts as better from two standard errors. The agent counts as
 * AHEAD only from three standard errors over `minScoredAhead` (100) events,
 * and even then it is "ahead so far, could still be luck" and must be
 * acknowledged. That verdict is recomputed after every settlement, for every
 * agent: at two standard errors and 30 markets, one of twelve agents with
 * exactly the market's skill was shown as beating it 82% of the time, in
 * green, with no tick-box. It reads the AGENT row (`source: 'mcp'`), not the overall
 * one: the Analyse button's forecasts are the user's clicks, not the agent's
 * record, and must not vouch for it.
 */
export function agentRecord(board: ForecastScoreboard | null, paper: PaperBook | null): AgentRecord {
  const paperPnlUsd = paperPnl(paper);
  const notes: string[] = [];
  if (paper === null) notes.push('Paper book not loaded, so paper P&L is unknown.');
  else if (paperPnlUsd === null) notes.push('Paper P&L unknown: a paper position has no bid to mark it at.');
  else if (paperPnlUsd < 0) notes.push(`The paper book is DOWN ${usd(paperPnlUsd)} (realised + open, net of fees).`);

  const minScored = board?.minScored ?? 30;
  const base = { minScored, paperPnlUsd, notes };
  if (!board) {
    return {
      ...base, verdict: 'unavailable', forecasts: null, settled: 0, skill: null, tone: 'bad',
      headline: 'The scoreboard is unavailable, so there is no evidence your agent beats the market.',
      needsAck: true,
    };
  }
  const row = board.bySource.find((r) => r.source === 'mcp') ?? null;
  const wide = wideNote(row);
  if (wide) notes.push(wide);
  // byForecaster is capped (24 forecasters), so with more than that this is a
  // floor — still a number someone counted, never an invented one.
  const forecasts = board.byForecaster
    ? board.byForecaster.filter((f) => f.source === 'mcp').reduce((a, f) => a + f.total, 0)
    : null;
  const settled = row?.nPaired ?? 0;
  const skill = row?.skill ?? null;
  const rest = { ...base, forecasts, settled, skill };

  // Only a count that says zero is "none"; an older backend without the
  // breakdown falls through to "too few", which is still a warning.
  if (forecasts === 0) {
    return {
      ...rest, verdict: 'none', tone: 'bad', needsAck: true,
      headline: 'Your agents have not recorded a single forecast yet. There is no evidence they beat the market.',
    };
  }
  // The backend's verdict, re-checked against the count it should rest on:
  // a confident verdict over too few markets is downgraded, never trusted.
  const v = row?.verdict ?? 'too-few';
  if (v === 'too-few' || settled < minScored) {
    return {
      ...rest, verdict: 'too-few', tone: 'warn', needsAck: true,
      headline: `Not enough settled forecasts yet to tell if it beats the market (${settled} of ${minScored} needed).`,
    };
  }
  if (v === 'market-better') {
    return {
      ...rest, verdict: 'worse', tone: 'bad', needsAck: true,
      headline: `So far it does NOT beat the market price: the market was more accurate (n=${settled}).`,
    };
  }
  // "Ahead" claimed on fewer events than the scoreboard itself asks for (an
  // older backend said it from 30) is downgraded the same way.
  if (v === 'indistinguishable' || settled < aheadNeeds(board)) {
    return {
      ...rest, verdict: 'no-edge', tone: 'warn', needsAck: true,
      headline: `So far it does NOT beat the market price: no measurable difference (n=${settled}).`,
    };
  }
  const losing = paperPnlUsd !== null && paperPnlUsd < 0;
  return {
    ...rest, verdict: 'beats', tone: losing ? 'warn' : 'good', needsAck: true,
    headline: `Ahead of the market so far (n=${settled}). It could still be luck.`,
  };
}

/**
 * ONE named agent's record, from its own scoreboard row and its own paper
 * book. Same thresholds and wording rules as agentRecord: a confident verdict
 * on too few markets is downgraded, a missing number is a dash, and a record
 * that is weak or missing says so. Each agent stands on its own forecasts —
 * a careful researcher's good record must not vouch for a sports gambler.
 */
export function agentRecordFor(
  board: ForecastScoreboard | null, paper: AgentPaperSummary | null | undefined, agentId: string,
): AgentRecord {
  // No paper fills is no paper record — a dash, not a $0.00 nobody earned.
  const traded = !!paper && paper.fills > 0;
  const paperPnlUsd = traded && paper.unrealizedUsd !== null
    ? paper.realizedUsd + paper.unrealizedUsd : null;
  const notes: string[] = [];
  if (!traded) notes.push('No paper trades yet.');
  else if (paperPnlUsd === null) notes.push('Paper P&L unknown: a position has no bid to mark it at.');
  else if (paperPnlUsd < 0) notes.push(`Paper is DOWN ${usd(paperPnlUsd)} (realised + open, net of fees).`);
  const minScored = board?.minScored ?? 30;
  const base = { minScored, paperPnlUsd, notes };
  if (!board || !board.byAgent) {
    return {
      ...base, verdict: 'unavailable', forecasts: null, settled: 0, skill: null, tone: 'bad',
      headline: 'No scoreboard for this agent.', needsAck: true,
    };
  }
  const row = board.byAgent.find((r) => r.agentId === agentId) ?? null;
  const wide = wideNote(row);
  if (wide) notes.push(wide);
  const forecasts = row?.total ?? 0;
  const settled = row?.nPaired ?? 0;
  const skill = row?.skill ?? null;
  const rest = { ...base, forecasts, settled, skill };
  if (!row || forecasts === 0) {
    return { ...rest, verdict: 'none', tone: 'bad', needsAck: true, headline: 'No forecasts yet.' };
  }
  if (row.verdict === 'too-few' || settled < minScored) {
    return { ...rest, verdict: 'too-few', tone: 'warn', needsAck: true, headline: `Too few settled (${settled} of ${minScored}).` };
  }
  if (row.verdict === 'market-better') {
    return { ...rest, verdict: 'worse', tone: 'bad', needsAck: true, headline: `The market beat it (n=${settled}).` };
  }
  if (row.verdict === 'indistinguishable' || settled < aheadNeeds(board)) {
    return { ...rest, verdict: 'no-edge', tone: 'warn', needsAck: true, headline: `No measurable edge (n=${settled}).` };
  }
  const losing = paperPnlUsd !== null && paperPnlUsd < 0;
  return {
    ...rest, verdict: 'beats', tone: losing ? 'warn' : 'good', needsAck: true,
    headline: `Ahead of the market so far (n=${settled}). It could still be luck.`,
  };
}

/** The scoreboard's own bar for "ahead", read loosely: the field is newer
 *  than the shared type. */
function aheadNeeds(board: ForecastScoreboard): number {
  const n = (board as { minScoredAhead?: unknown }).minScoredAhead;
  return typeof n === 'number' && Number.isFinite(n) ? n : 100;
}

/** How many forecasts the head-to-head left out because the market's quote
 *  was too wide for its middle to be a price. Said, never hidden. */
function wideNote(row: unknown): string | null {
  const n = (row as { nWideSpread?: unknown } | null)?.nWideSpread;
  if (typeof n !== 'number' || !(n > 0)) return null;
  return `Forecasts not compared with the market, because its bid and ask were too far apart to count as a price: ${n}.`;
}

function paperPnl(paper: PaperBook | null): number | null {
  if (!paper) return null;
  let unreal = 0;
  for (const p of paper.positions) {
    if (p.unrealizedUsd === null) return null;
    unreal += p.unrealizedUsd;
  }
  return paper.realizedUsd + unreal;
}

// ── Production keys ─────────────────────────────────────────────────────────

/** The last on-click "Verify" of the PRODUCTION keys. Tied to the key's
 *  fingerprint so a verify of the old key never vouches for a replaced one. */
export interface KeyVerify {
  ok: boolean;
  message: string;
  fingerprint: string;
  balanceUsd?: number | null;
}

// ── The checklist ───────────────────────────────────────────────────────────

/** ok: done. warn: done, with something the user acknowledged. apply: will
 *  be done by the Go live button. block: Go live stays disabled. */
export type StepState = 'ok' | 'warn' | 'apply' | 'block';
export type StepId = 'keys' | 'record' | 'agents' | 'caps' | 'approval' | 'env';
export type AccountStepId = 'keys' | 'engines' | 'ack';

export interface GoLiveStep {
  id: StepId;
  state: StepState;
  title: string;
  detail: string;
}

export interface GoLiveInput {
  config: Cfg;
  creds: CredentialsStatusAll | null;
  verify: KeyVerify | null;
  record: AgentRecord;
  recordAck: boolean;
  caps: AgentCaps;
  approval: boolean;
  /** Turning approval off went through its own red confirm. */
  approvalOffAck: boolean;
  /** The named agents ticked to go live. The rest stay on paper. */
  liveAgentIds: string[];
}

export interface GoLiveChecklist {
  steps: GoLiveStep[];
  ready: boolean;
}

export function goLiveChecklist(i: GoLiveInput): GoLiveChecklist {
  const steps: GoLiveStep[] = [
    keysStep(i), recordStep(i), agentsStep(i), capsStep(i), approvalStep(i), envStep(i),
  ];
  return { steps, ready: steps.every((s) => s.state !== 'block') };
}

/** Enabled agents only: a switched-off agent cannot trade, so offering it a
 *  live tick would be consent to nothing. */
export function liveCandidates(c: Cfg): McpAgent[] {
  return agentsOf(c).filter((a) => a.enabled);
}

/** The ticks the step opens with: the agents already set to live, or — when
 *  there is just one agent — that one. Never every agent by default. */
export function defaultLiveSelection(c: Cfg): string[] {
  const cands = liveCandidates(c);
  const already = cands.filter((a) => a.mode === 'live').map((a) => a.id);
  if (already.length) return already;
  return cands.length === 1 ? [cands[0].id] : [];
}

function selectedAgents(c: Cfg, ids: string[]): McpAgent[] {
  return liveCandidates(c).filter((a) => ids.includes(a.id));
}

function agentsStep({ config, liveAgentIds }: GoLiveInput): GoLiveStep {
  const base = { id: 'agents' as const, title: 'Which agents go live' };
  const sel = selectedAgents(config, liveAgentIds);
  if (!sel.length) {
    return { ...base, state: 'block', detail: 'Tick at least one agent. Unticked agents keep trading on paper.' };
  }
  const rest = liveCandidates(config).length - sel.length;
  return {
    ...base, state: 'ok',
    detail: `${sel.map((a) => a.name).join(', ')} ${sel.length === 1 ? 'goes' : 'go'} live`
      + (rest ? `; ${rest} other${rest === 1 ? '' : 's'} stay${rest === 1 ? 's' : ''} on paper.` : '.'),
  };
}

function keysStep({ creds, verify }: GoLiveInput): GoLiveStep {
  return keyState(creds, verify);
}

/** The Kalshi key, saved and verified on a click. Shared by the agents' Go
 *  live and the account's: both end in real orders under this key. */
function keyState(creds: CredentialsStatusAll | null, verify: KeyVerify | null): GoLiveStep {
  const base = { id: 'keys' as const, title: 'Kalshi API key' };
  if (!creds) {
    return { ...base, state: 'block', detail: 'Key status is unavailable (is the backend running?).' };
  }
  const p = creds.production;
  if (!p?.hasApiKey || !p?.hasRsaKey) {
    return { ...base, state: 'block', detail: 'No Kalshi key saved. Add a key from kalshi.com on the API Keys page — Paper never needed one, Live does.' };
  }
  if (!verify || verify.fingerprint !== p.fingerprint) {
    return { ...base, state: 'block', detail: 'Saved, not verified yet. Verify makes one signed balance read on your Kalshi account.' };
  }
  if (!verify.ok) {
    return { ...base, state: 'block', detail: `Kalshi rejected this key: ${verify.message}` };
  }
  const bal = typeof verify.balanceUsd === 'number' ? ` · balance ${usd(verify.balanceUsd)}` : '';
  return { ...base, state: 'ok', detail: `Verified with Kalshi${bal}.` };
}

function recordStep({ record, recordAck }: GoLiveInput): GoLiveStep {
  const base = { id: 'record' as const, title: "Your agent's record", detail: record.headline };
  if (!record.needsAck) return { ...base, state: 'ok' };
  return { ...base, state: recordAck ? 'warn' : 'block' };
}

function capsStep({ caps }: GoLiveInput): GoLiveStep {
  const problem = capsProblem(caps);
  const base = { id: 'caps' as const, title: 'Caps' };
  if (problem) return { ...base, state: 'block', detail: problem };
  return {
    ...base, state: 'ok',
    detail: `${usd(caps.mcpMaxOrderUsd)}/order · ${usd(caps.mcpDailySpendUsd)}/day · ${caps.mcpMaxPositions} positions · stop after ${usd(caps.mcpDailyLossUsd)} lost in a day`,
  };
}

function approvalStep({ approval, approvalOffAck }: GoLiveInput): GoLiveStep {
  const base = { id: 'approval' as const, title: 'Approvals' };
  if (approval) return { ...base, state: 'ok', detail: 'Every live order waits for your approval.' };
  if (approvalOffAck) {
    return { ...base, state: 'warn', detail: 'OFF: orders that pass the rails are sent without asking you.' };
  }
  return { ...base, state: 'block', detail: 'Turning approvals off needs its own confirmation.' };
}

function envStep({ config }: GoLiveInput): GoLiveStep {
  const base = { id: 'env' as const, title: 'Account mode' };
  if (config?.accountMode === 'live') {
    return { ...base, state: 'ok', detail: 'The app is already Live.' };
  }
  return { ...base, state: 'apply', detail: 'In Paper. Go live switches the whole app to Live — every armed engine listed below becomes real money.' };
}

// ── The account's Go live (Paper -> Live) ───────────────────────────────────

export interface AccountGoLiveInput {
  config: Cfg;
  creds: CredentialsStatusAll | null;
  verify: KeyVerify | null;
  /** The arms that become real money (liveEngines.liveSwitchLines). */
  armed: string[];
  /** "I understand this uses real money", ticked. */
  ack: boolean;
}

export interface AccountGoLiveStep {
  id: AccountStepId;
  state: StepState;
  title: string;
  detail: string;
}

/**
 * Paper -> Live for the whole app. Three things, each with its real state:
 * a Kalshi key saved and verified on a click, the list of every arm that
 * starts spending real money, and an explicit acknowledgement. Going back to
 * Paper needs none of this — narrowing is always safe.
 */
export function accountGoLiveChecklist(i: AccountGoLiveInput): { steps: AccountGoLiveStep[]; ready: boolean } {
  const keys = keyState(i.creds, i.verify);
  const engines: AccountGoLiveStep = i.armed.length
    ? { id: 'engines', state: 'warn', title: 'What starts using real money',
      detail: `${i.armed.length} armed: ${i.armed.join(' · ')}` }
    : { id: 'engines', state: 'ok', title: 'What starts using real money',
      detail: 'Nothing is armed to trade on its own. Orders you place yourself will use real funds.' };
  const ack: AccountGoLiveStep = i.ack
    ? { id: 'ack', state: 'ok', title: 'Real money', detail: 'You confirmed that Live orders spend your real Kalshi balance.' }
    : { id: 'ack', state: 'block', title: 'Real money', detail: 'Tick the box to confirm Live orders spend your real Kalshi balance.' };
  const steps: AccountGoLiveStep[] = [{ ...keys, id: 'keys' }, engines, ack];
  return { steps, ready: steps.every((s) => s.state !== 'block') };
}

/** The one write the account's Go live makes. Nothing else: every engine's
 *  own live switch stays exactly where the user left it. */
export function accountGoLivePatch(): Partial<TraderConfig> {
  return { accountMode: 'live' };
}

/** Back to Paper: the account mode only. Always allowed; the UI confirms it
 *  because Paper also pauses the exits managing REAL positions (Paper signs
 *  nothing), while those positions stay open on Kalshi. */
export function backToPaperAccountPatch(): Partial<TraderConfig> {
  return { accountMode: 'paper' };
}

// ── What Go live writes ─────────────────────────────────────────────────────

export interface GoLiveDraft {
  caps: AgentCaps;
  approval: boolean;
  approvalOffAck: boolean;
  /** The agents ticked in "Which agents go live". */
  liveAgentIds: string[];
}

/**
 * The ONE config patch the Go live button writes, or `null` when the caps are
 * invalid or no agent is ticked. Only what the final summary showed: the
 * environment (only if it has to change), trade mode, the caps that differ
 * from what is set, the approval switch, and each agent's mode — ticked ones
 * live, every other one paper, so the agents that can spend after this are
 * exactly the ones the summary named (an agent set live in an earlier session
 * and not ticked now is put back on paper, not silently carried over). Never
 * the MCP server, Autopilot, permissions, the minimum edge, any agent's rules
 * or any other engine — the user did not confirm those here.
 *
 * Approval stays ON unless it was turned off through its own confirm: an
 * unacknowledged `false` is not consent, the same rule the backend applies
 * to a config value that isn't an explicit False.
 */
export function goLivePatch(config: Cfg, draft: GoLiveDraft): Partial<TraderConfig> | null {
  if (capsProblem(draft.caps)) return null;
  const live = new Set(selectedAgents(config, draft.liveAgentIds).map((a) => a.id));
  if (!live.size) return null;
  const patch: Partial<TraderConfig> = { mcpTradeMode: 'live' };
  if (config?.accountMode !== 'live') patch.accountMode = 'live';
  const cur = currentCaps(config);
  for (const k of CAP_KEYS) {
    if (draft.caps[k] !== cur[k]) patch[k] = draft.caps[k];
  }
  patch.mcpLiveApproval = !(draft.approval === false && draft.approvalOffAck);
  patch.mcpAgents = agentsOf(config).map((a) => ({ ...a, mode: live.has(a.id) ? 'live' : 'paper' }));
  return patch;
}

/** What the checklist opens with when the user changes a live setup: what is in
 *  force NOW. Approvals off stays off, and says so in its step: it had its own
 *  red confirm when it was switched off, and flipping it back unseen would be a
 *  change nobody chose. */
export function liveDraft(c: Cfg): GoLiveDraft {
  const asks = c?.mcpLiveApproval !== false;
  return {
    caps: currentCaps(c), approval: asks, approvalOffAck: !asks, liveAgentIds: defaultLiveSelection(c),
  };
}

/** Names of the agents that go live with this draft, for the summary. */
export function goLiveAgentNames(config: Cfg, draft: Pick<GoLiveDraft, 'liveAgentIds'>): string[] {
  return selectedAgents(config, draft.liveAgentIds).map((a) => a.name);
}

/** "Back to paper": trade mode only. The account mode is left alone — the
 *  user may be Live for the terminal or another engine, and flipping it here
 *  would be a side effect nobody asked for. */
export function backToPaperPatch(): Partial<TraderConfig> {
  return { mcpTradeMode: 'paper' };
}

/** The final confirm's summary of what Go live does. With `agentNames`, it
 *  names exactly who can spend. */
export function goLiveSummary(draft: Omit<GoLiveDraft, 'liveAgentIds'> & { liveAgentIds?: string[] },
  agentNames: string[] = []): string {
  const ask = draft.approval || !draft.approvalOffAck
    ? 'each needing your approval'
    : 'WITHOUT asking you per order';
  const head = `Your agents can place real orders on Kalshi, up to ${usd(draft.caps.mcpDailySpendUsd)}/day `
    + `(${usd(draft.caps.mcpMaxOrderUsd)} per order, at most ${draft.caps.mcpMaxPositions} open positions, `
    + `buys stop after ${usd(draft.caps.mcpDailyLossUsd)} lost in a day), ${ask}.`;
  if (!agentNames.length) return head;
  return `${head} Live: ${agentNames.join(', ')}. Every other agent trades on paper, and each live `
    + 'agent\'s own rules and caps still apply on top.';
}

/** Enabled agents set to live — the ones that spend while the global mode is
 *  live. Empty when the global mode is not live. */
export function liveAgents(c: Cfg): McpAgent[] {
  if (c?.mcpTradeMode !== 'live') return [];
  return agentsOf(c).filter((a) => a.enabled && a.mode === 'live');
}

/** Live on real money: what the red bar on the AI Agents page keys on.
 *  The app Live, the global mode live, AND at least one agent that can act
 *  on it — a global "live" with every agent on paper spends nothing. */
export function agentsLiveOnProduction(c: Cfg): boolean {
  return c?.accountMode === 'live' && liveAgents(c).length > 0;
}

/** Live mode does nothing until an agent can reach the app. Said on the final
 *  confirm, because "you are live" with no client connected reads as broken
 *  later — and the moment one connects, it can spend. */
export function noAgentReachable(c: Cfg): boolean {
  return !c?.mcpEnabled && !c?.autopilotEnabled;
}
