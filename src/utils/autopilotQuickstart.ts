import type { TraderConfig } from '@shared/types';
import type { AiProvider } from '@shared/market';
import { DEFAULT_AGENT_ID, isValidAgentId } from '@shared/agents';
import { fmtNum } from './format';

/**
 * The Autopilot quickstart's content and its one config write, kept pure so
 * the part that decides what reaches settings is testable without a window.
 *
 * The quickstart writes NOTHING until Start. It then sends exactly
 * one patch through `config.update` (the same path, and the same backend
 * validation, as the Autopilot panel's own inputs), and that patch can only
 * ever say paper: `buildQuickstartPatch` has no way to express live, and a
 * test holds it to that.
 */

export interface ProviderInfo {
  id: AiProvider;
  name: string;
  /** 'key' = cloud account with an API key; 'local' = a program on this PC. */
  needs: 'key' | 'local';
  /** Where to get the key, or the app. Hardcoded official pages only. */
  getUrl: string;
  /** The button to that page, for a program. All key pages share one label. */
  getLabel?: string;
  /** What the first screen is called. */
  title: string;
  /** What a key costs, said before the user goes and makes one. */
  note?: string;
  /** Said when a pasted key turned out to be this provider's. */
  switched?: string;
  blurb: string;
}

/** Google first: its key is free to start, the others cost money before the
 *  user has seen anything. */
export const PROVIDERS: ProviderInfo[] = [
  {
    id: 'gemini', name: 'Gemini', needs: 'key',
    getUrl: 'https://aistudio.google.com/app/apikey',
    title: 'Get a free Google key',
    switched: 'This is a Google key, so we switched to Google.',
    blurb: 'Google. Has a free tier with tight limits.',
  },
  {
    id: 'anthropic', name: 'Claude', needs: 'key',
    getUrl: 'https://platform.claude.com/settings/keys',
    title: 'Get a Claude key',
    note: 'You pay per use. Claude Pro does not include a key.',
    switched: 'This is a Claude key, so we switched to Claude.',
    blurb: 'Anthropic. Strong at reading rules and reasoning. Pay per use.',
  },
  {
    id: 'openai', name: 'OpenAI', needs: 'key',
    getUrl: 'https://platform.openai.com/api-keys',
    title: 'Get an OpenAI key',
    note: 'You pay per use. ChatGPT Plus does not include a key.',
    switched: 'This is an OpenAI key, so we switched to OpenAI.',
    blurb: 'GPT models. Pay per use.',
  },
  {
    id: 'openrouter', name: 'OpenRouter', needs: 'key',
    getUrl: 'https://openrouter.ai/settings/keys',
    title: 'Get an OpenRouter key',
    note: 'You pay per use. Some models are free.',
    switched: 'This is an OpenRouter key, so we switched to OpenRouter.',
    blurb: 'One key for hundreds of models. Reports what each run really cost.',
  },
  {
    id: 'ollama', name: 'Ollama', needs: 'local',
    getUrl: 'https://ollama.com/download', getLabel: 'Download Ollama',
    title: 'Start Ollama on this computer',
    blurb: 'Runs a model on this computer. Free, private, needs a decent PC.',
  },
  {
    id: 'lmstudio', name: 'LM Studio', needs: 'local',
    getUrl: 'https://lmstudio.ai/download', getLabel: 'Download LM Studio',
    title: 'Start LM Studio on this computer',
    blurb: 'Runs a model on this computer with a friendly app. Free and private.',
  },
];

export const LOCAL_HOWTO: Partial<Record<AiProvider, string[]>> = {
  ollama: [
    'Install Ollama and open it.',
    'Download a model that can use tools. In a terminal: ollama pull llama3.1:8b',
    'Come back here and press "Check".',
  ],
  lmstudio: [
    'Install LM Studio and download a model.',
    'Set the context length to 16384 or more, then load the model.',
    'Open the Developer tab and start the local server.',
    'Come back here and press "Check".',
  ],
};

/** A run does not fit a smaller window: LM Studio would cut it or refuse it halfway. */
export const MIN_CONTEXT = 16384;

/**
 * Whose key this is, by its shape, or null. People paste the key they have, not
 * the one the screen asked for. A bare "sk-" counts only once it is long, or
 * typing a Claude key by hand would switch to OpenAI on the way.
 */
export function providerFromKey(key: string): AiProvider | null {
  const k = key.trim();
  if (k.startsWith('AIza')) return 'gemini';
  if (k.startsWith('sk-ant-')) return 'anthropic';
  if (k.startsWith('sk-or-')) return 'openrouter';
  return k.startsWith('sk-') && k.length >= 20 ? 'openai' : null;
}

export interface Mission {
  id: string;
  title: string;
  blurb: string;
  prompt: string;
}

/**
 * Missions are instructions to the model, not rails. Every one is written to
 * fit the rails it runs under anyway (forecast before any buy, edge after
 * Kalshi's fee, paper fills against the real book) and none promises a
 * profit. The tool names are the real ones in python/mcp_server.py.
 */
export const MISSIONS: Mission[] = [
  {
    id: 'closing',
    title: 'Closing soon: forecast, then paper-trade',
    blurb: 'Looks at markets closing in 48 hours. Trades on paper only when its edge is real.',
    prompt:
      'Find busy markets that end in the next 48 hours (discover_markets, column "volume", within_hours 48, min_minutes 60). '
      + 'Pick three you can actually reason about and read each one\'s rules with get_market. '
      + 'Save a calibrated forecast for all three with one record_forecasts call, including the '
      + 'ones you would not trade. Paper-trade only where your edge after Kalshi\'s fee clears '
      + 'the minimum: one order, up to 10 contracts. Most runs should end with forecasts and no '
      + 'trade. In your report, list each forecast next to the market price.',
  },
  {
    id: 'positions',
    title: 'Watch my agent\'s positions',
    blurb: 'Re-checks what the agent already holds and flags risks. Opens nothing new.',
    prompt:
      'Review the open positions in the agent portfolio (get_portfolio). For each one, re-read '
      + 'the market and its rules with get_market, note what has changed since it was opened, and '
      + 'record an updated forecast. Flag anything risky in your report: a price that has moved '
      + 'hard against the position, a close or settlement coming up soon, or rules that could '
      + 'settle it in a surprising way. Do not open new positions. Only sell if your updated '
      + 'forecast says a position is clearly worth less than the current bid.',
  },
  {
    id: 'crypto15m',
    title: 'Crypto 15-minute: forecast only',
    blurb: 'Forecasts the fast Bitcoin and Ethereum markets. Never places an order.',
    prompt:
      'Find the Bitcoin and Ethereum markets that close within the next hour, including the '
      + '15-minute ones (discover_markets with column "closing", or search_markets for "Bitcoin" '
      + 'and "Ethereum"). For each, read the rules: which price source settles it, and at what '
      + 'time. Then record a forecast with your reasoning. Do not place any orders: this mission '
      + 'is only to learn whether your forecasts beat the market price on fast markets. Keep the '
      + 'report short: ticker, your fair value, the market price.',
  },
  {
    id: 'research',
    title: 'Research only, no trades',
    blurb: 'Forecasts busy markets and reports where it disagrees with the price.',
    prompt:
      'Browse trending and high-volume markets (discover_markets, columns "trending" and '
      + '"volume"). Pick a handful you can reason about, read their rules, and record honest '
      + 'forecasts. Do not place any orders. In your report, list the three markets where your '
      + 'forecast differs most from the price, and say plainly why you might be wrong.',
  },
];

/** 'own' = the numbers the user set in the Autopilot panel. */
export type BudgetId = 'light' | 'standard' | 'heavy' | 'own';

export interface BudgetPreset {
  id: BudgetId;
  label: string;
  blurb: string;
  intervalMin: number;
  maxRunsPerDay: number;
  dailyTokenBudget: number;
  maxSteps: number;
}

/** All inside the Autopilot panel's own input bounds (15-1440 min, 1-96
 *  runs, 50k-50M tokens, 3-40 steps), so nothing is clamped on the way in.
 *  Light has 12 steps because the default job takes about 8 when nothing goes
 *  wrong: a limit of 8 could stop a run before its forecasts are saved. */
export const BUDGETS: BudgetPreset[] = [
  {
    id: 'light', label: 'Light', blurb: 'A few careful looks a day. Cheapest.',
    intervalMin: 240, maxRunsPerDay: 3, dailyTokenBudget: 300_000, maxSteps: 12,
  },
  {
    id: 'standard', label: 'Standard', blurb: 'Every two hours, a solid look each time.',
    intervalMin: 120, maxRunsPerDay: 6, dailyTokenBudget: 1_000_000, maxSteps: 16,
  },
  {
    id: 'heavy', label: 'Heavy', blurb: 'Hourly and thorough. Costs the most.',
    intervalMin: 60, maxRunsPerDay: 12, dailyTokenBudget: 3_000_000, maxSteps: 20,
  },
];

/** Agent runs are mostly input: every tool result is read back in. */
export const INPUT_SHARE = 0.9;

/**
 * Dollars if a whole day's token budget is spent, at a published price, or
 * null when there is no published price. The budget is a hard cap enforced
 * before each call, so this is the most a day can cost at that price (give
 * or take one call's overshoot), not a typical day.
 */
export function maxDailyCostUsd(
  tokensPerDay: number,
  price: { inPerMTok: number; outPerMTok: number } | undefined | null,
): number | null {
  if (!price || !Number.isFinite(tokensPerDay) || tokensPerDay <= 0) return null;
  const perM = INPUT_SHARE * price.inPerMTok + (1 - INPUT_SHARE) * price.outPerMTok;
  return Math.round((tokensPerDay / 1e6) * perM * 100) / 100;
}

/** What it costs, said right above Start. Dollars only where a price is
 *  published. Google's line names billing, because "free" ends the moment it
 *  is on in the user's account. */
export function costLine(args: {
  provider: AiProvider;
  model: string;
  budget: BudgetPreset;
  prices?: Record<string, { inPerMTok: number; outPerMTok: number }>;
}): string {
  const info = PROVIDERS.find((p) => p.id === args.provider);
  if (info?.needs === 'local') return 'Free. It runs on this computer.';
  if (args.provider === 'gemini') {
    return "Free within Google's limits. If billing is on in your Google account, Google may charge you.";
  }
  const usd = maxDailyCostUsd(args.budget.dailyTokenBudget, args.prices?.[args.model]);
  if (args.provider === 'anthropic' && usd !== null) {
    return `Up to about $${usd.toFixed(2)} a day, paid to Anthropic.`;
  }
  return `${info?.name ?? args.provider} charges you per use. It stops after ${fmtNum(args.budget.dailyTokenBudget)} tokens a day.`;
}

export const MISSION_MAX = 2000;

export const CLAUDE_MODEL = 'claude-sonnet-5-6';
/** What a new settings file holds (electron/system/settings-store.ts), now and
 *  before 7.0.0. Nobody picked either, and each costs at least twice as much
 *  as CLAUDE_MODEL. */
const SHIPPED_MODELS = ['claude-opus-5-6', 'claude-opus-5'];

type Config = Partial<TraderConfig> | null | undefined;

const setUpBefore = (c: Config): boolean => !!c?.autopilotEnabled || !!c?.autopilotMission?.trim();

/** The model to start with: the user's own pick for this provider, else ours.
 *  '' lets the backend use its default (LM Studio: whichever is loaded). */
export function startModel(c: Config, provider: AiProvider): string {
  const theirs = c?.aiProvider === provider ? c.aiModel?.trim() : '';
  if (theirs && (!SHIPPED_MODELS.includes(theirs) || setUpBefore(c))) return theirs;
  return provider === 'anthropic' ? CLAUDE_MODEL : '';
}

/**
 * The job and budget to start with. Someone who set Autopilot up before keeps
 * their own words and numbers: this setup also opens when only a key is
 * missing, and Start would otherwise write our defaults over them.
 */
export function startJob(c: Config): { missionId: string; budget: BudgetPreset } {
  if (!c) return { missionId: MISSIONS[0].id, budget: BUDGETS[0] };
  const text = c.autopilotMission?.trim();
  const own: BudgetPreset = {
    id: 'own', label: 'Your own', blurb: 'The numbers you set yourself.',
    intervalMin: c.autopilotIntervalMin ?? 60,
    maxRunsPerDay: c.autopilotMaxRunsPerDay ?? 12,
    dailyTokenBudget: c.autopilotDailyTokenBudget ?? 1_500_000,
    maxSteps: c.autopilotMaxSteps ?? 15,
  };
  // A new settings file's own numbers: nobody chose those.
  const shipped = own.intervalMin === 60 && own.maxRunsPerDay === 12
    && own.dailyTokenBudget === 1_500_000 && own.maxSteps === 15;
  if (!setUpBefore(c) && shipped) return { missionId: MISSIONS[0].id, budget: BUDGETS[0] };
  const same = (b: BudgetPreset): boolean => b.intervalMin === own.intervalMin
    && b.maxRunsPerDay === own.maxRunsPerDay && b.dailyTokenBudget === own.dailyTokenBudget
    && b.maxSteps === own.maxSteps;
  return {
    missionId: text ? MISSIONS.find((m) => m.prompt === text)?.id ?? 'own' : MISSIONS[0].id,
    budget: BUDGETS.find(same) ?? own,
  };
}

/**
 * The one config write the quickstart makes. Paper, always: `mcpTradeMode`
 * is written as 'paper' whatever it was, including 'live' (Autopilot uses the
 * same mode as every connected agent, so leaving live in place would make a
 * "quickstart" a live trader). The caller says so on screen before the user
 * confirms.
 */
export function buildQuickstartPatch(args: {
  provider: AiProvider;
  model: string;
  mission: string;
  budget: BudgetPreset;
  /** The named agent Autopilot runs as (its guide and rules apply). Default
   *  when not given. Never changes that agent's own mode: under the paper
   *  trade mode this patch writes, every agent trades paper. */
  agentId?: string;
}): Partial<TraderConfig> {
  const clamp = (v: number, lo: number, hi: number): number =>
    Math.min(hi, Math.max(lo, Math.round(v)));
  return {
    aiProvider: args.provider,
    aiModel: args.model.trim(),
    autopilotMission: args.mission.trim().slice(0, MISSION_MAX),
    autopilotIntervalMin: clamp(args.budget.intervalMin, 15, 1440),
    autopilotMaxRunsPerDay: clamp(args.budget.maxRunsPerDay, 1, 96),
    autopilotDailyTokenBudget: clamp(args.budget.dailyTokenBudget, 50_000, 50_000_000),
    autopilotMaxSteps: clamp(args.budget.maxSteps, 3, 40),
    mcpTradeMode: 'paper',
    autopilotEnabled: true,
    autopilotAgentId: isValidAgentId(args.agentId) ? args.agentId : DEFAULT_AGENT_ID,
  };
}
