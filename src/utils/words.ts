/**
 * The engine's own state words ('filled', 'paper'), as the user reads them.
 * They arrive as data, so the language files cannot find them on the page; this
 * is the one place that names them. A word not listed shows as it came.
 * Only for display: code keeps comparing the raw value.
 */
const WORDS: Record<string, { label: string }> = {
  paper: { label: 'paper' }, live: { label: 'live' },
  PAPER: { label: 'PAPER' }, LIVE: { label: 'LIVE' }, MONITOR: { label: 'MONITOR' }, OFF: { label: 'OFF' },
  whale: { label: 'whale' }, momentum: { label: 'momentum' }, manual: { label: 'manual' }, external: { label: 'imported' },
  pending: { label: 'pending' }, submitted: { label: 'submitted' }, partial: { label: 'partial' },
  filled: { label: 'filled' }, canceled: { label: 'canceled' }, expired: { label: 'expired' },
  rejected: { label: 'rejected' }, error: { label: 'error' }, open: { label: 'open' },
  exited: { label: 'exited' }, settled: { label: 'settled' }, settlement: { label: 'held to the end' },
  stop_loss: { label: 'stopped out' }, take_profit: { label: 'took profit' },
  unfilled_expired: { label: 'not filled' }, directional: { label: 'directional' },
  running: { label: 'running' }, starting: { label: 'starting' }, stopped: { label: 'stopped' }, crashed: { label: 'crashed' },
};

export const say = (raw: string): string => (Object.hasOwn(WORDS, raw) ? WORDS[raw].label : raw);

/**
 * The main bot's reason for passing on a trade ("net edge -3.1 < 5"), in words.
 * The engine's own wording stays in its log; this is what the Dashboard shows.
 * A reason it does not know is shown as it came.
 */
export function plainSkip(why: string): string {
  let m: RegExpMatchArray | null;
  if ((m = why.match(/^net edge (-?[\d.]+) < (-?[\d.]+)$/))) return `edge after fees was ${m[1]}, your minimum is ${m[2]}`;
  if ((m = why.match(/^edge (-?[\d.]+) < (-?[\d.]+)$/))) return `edge was ${m[1]}, your minimum is ${m[2]}`;
  if ((m = why.match(/^conf (-?[\d.]+) < (-?[\d.]+)$/))) return `confidence was ${m[1]}, your minimum is ${m[2]}`;
  if ((m = why.match(/^market volume (\d+) < (\d+)$/))) return `too little traded in that market (${m[1]}, your minimum is ${m[2]})`;
  if ((m = why.match(/^entry (\d+)c < (\d+)c$/))) return `price ${m[1]}¢ is under your minimum of ${m[2]}¢`;
  if ((m = why.match(/^entry (\d+)c > (\d+)c$/))) return `price ${m[1]}¢ is over your maximum of ${m[2]}¢`;
  if ((m = why.match(/^resolves in ~(\d+)d > max (\d+)d$/))) return `it ends in about ${m[1]} days, your limit is ${m[2]}`;
  if ((m = why.match(/^category '([^']*)' not in/))) return `the ${m[1] || 'unnamed'} category is switched off`;
  if (why === 'whales disabled') return 'big-trade signals are switched off';
  if (why === 'momentum disabled') return 'price-move signals are switched off';
  if (why === 'convergence disabled') return 'convergence signals are switched off';
  if (/^no .*categories enabled$/.test(why)) return 'no category is switched on';
  if (why.startsWith('crypto15m series')) return 'a 15-minute crypto market, which the crypto engine handles';
  return why;
}
