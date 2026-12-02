/**
 * Share text that cannot pass paper off as money.
 *
 * Every "share to X" line and the stats card image read the same in Paper as
 * in Live — "Krypt Trader balance: $1,042.10 (+$42.10 since I started)" — so
 * a screenshot of imaginary money was indistinguishable from a real result,
 * which is exactly the kind of number people size real positions off. In any
 * mode but Live the text says (paper), once, right after "Krypt Trader".
 */
export const PAPER_TAG = '(paper trading)';

export function bragText(text: string, live: boolean): string {
  if (live) return text;
  if (text.includes(PAPER_TAG)) return text;
  const i = text.indexOf('Krypt Trader');
  if (i < 0) return `${PAPER_TAG} ${text}`;
  const at = i + 'Krypt Trader'.length;
  return `${text.slice(0, at)} ${PAPER_TAG}${text.slice(at)}`;
}
