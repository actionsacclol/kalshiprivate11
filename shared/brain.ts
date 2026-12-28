/**
 * The Brain (python/brain.py): the saved memory about making strategies that
 * the user and every connected AI share. The four kinds of note, in the order
 * the page shows them. The words on the screen live in src/pages/Brain.tsx,
 * where the translator finds them; code compares these ids, never a label.
 */
export const BRAIN_KINDS = ['research', 'failed', 'lesson', 'practice'] as const;
export type BrainKind = (typeof BRAIN_KINDS)[number];

/** brain.TITLE_MAX / BODY_MAX. The backend cuts to these whatever arrives. */
export const BRAIN_TITLE_MAX = 120;
export const BRAIN_BODY_MAX = 1500;

export interface BrainNote {
  id: number;
  kind: BrainKind;
  title: string;
  body: string;
  /** The saved strategy it is about, if one. */
  scriptId: string | null;
  /** 'you', 'mcp' (the Default agent) or 'mcp:<agent id>'. */
  who: string;
  whoName: string | null;
  byAgent: boolean;
  pinned: boolean;
  /** Seconds since 1970, as the backend keeps them. */
  createdAt: number;
  updatedAt: number;
}

/** One line of the app's own log of strategy tests. */
export interface BrainTest {
  id: number;
  at: number;
  who: string;
  whoName: string | null;
  byAgent: boolean;
  scriptId: string | null;
  scriptName: string | null;
  version: string;
  heldBack: boolean;
  dataKind: string | null;
  fromTs: number | null;
  toTs: number | null;
  /** replay.verdict's id, or 'no-trades'. */
  verdict: string;
  /** The engine titled it "Lost money in this test, but too close to call". */
  lostButClose: boolean;
  orders: number;
  events: number;
  evCents: number | null;
  lowCents: number | null;
  highCents: number | null;
  tries: number | null;
  runs: number;
}

export interface BrainData {
  notes: BrainNote[];
  tests: BrainTest[];
  counts: { notes: Record<BrainKind, number>; tests: number };
  limits: { title: number; body: number };
}

export interface BrainNoteDraft {
  id?: number;
  kind: BrainKind;
  title: string;
  body: string;
  scriptId?: string | null;
}
