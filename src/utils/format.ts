export const fmtUsd = (v: number | null | undefined, opts?: { sign?: boolean }): string => {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  // Rounded to the cent before anything is decided on it: 999.996 printed
  // "$1000.00" beside "$1,000.00", and a loss of a tenth of a cent "-$0.00" in red.
  const n = Math.round(v * 100) / 100 || 0;
  const sign = opts?.sign && n > 0 ? '+' : '';
  return `${sign}$${Math.abs(n) >= 1000 ? n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : n.toFixed(2)}`.replace(
    '$-',
    '-$',
  );
};

export const fmtPct = (v: number | null | undefined, dp = 1): string => {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  return `${v >= 0 ? '+' : ''}${v.toFixed(dp)}%`;
};

/** A SHARE of something (a win rate, a part of the balance): no sign. fmtPct
 *  is for changes; it wrote a win rate as "+62.5%" and a sizing as "≤+10%". */
export const fmtShare = (v: number | null | undefined, dp = 1): string => {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  return `${v.toFixed(dp)}%`;
};

export const fmtCents = (v: number | null | undefined): string => {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  return `${Math.round(v)}¢`;
};

/** Cents to a tenth, as Kalshi quotes them: a fair value of 0.4¢ is not "0¢",
 *  and 99.7¢ is not "100¢". Whole cents stay whole. */
export const fmtCentsTenths = (v: number | null | undefined): string => {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  return `${Math.round(v * 10) / 10}¢`;
};

/** A number with its sign: +7.5, -3.0, 0.0. Never "+-3.0". */
export const fmtSigned = (v: number, dp = 1): string => {
  const s = v.toFixed(dp);
  return v > 0 && Number(s) !== 0 ? `+${s}` : s;
};

export const fmtNum = (v: number | null | undefined, dp = 0): string => {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  return v.toLocaleString(undefined, {
    minimumFractionDigits: dp,
    maximumFractionDigits: dp,
  });
};

/** The backend's times are UTC, but some carry no zone (SQLite's
 *  `datetime('now')`), and JavaScript reads those as local time: "Next run at"
 *  was hours off for everyone not on UTC. */
export const parseTime = (iso: string): Date => {
  const m = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)$/.exec(iso.trim());
  return new Date(m ? `${m[1]}T${m[2]}Z` : iso);
};

export const fmtDateTime = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  try {
    const d = parseTime(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString(undefined, {
      year: 'numeric',
      month: 'short',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    });
  } catch {
    return iso;
  }
};

export const fmtTimeShort = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  try {
    const d = parseTime(iso);
    if (Number.isNaN(d.getTime())) return iso.slice(11, 19);
    return d.toLocaleTimeString(undefined, {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
  } catch {
    return iso;
  }
};

export const fmtRelative = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  try {
    const d = parseTime(iso).getTime();
    if (!Number.isFinite(d)) return iso;
    const diff = Math.max(0, Date.now() - d) / 1000;
    if (diff < 60) return `${Math.floor(diff)}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  } catch {
    return iso;
  }
};

export const cls = (...parts: (string | false | null | undefined)[]): string =>
  parts.filter(Boolean).join(' ');

export const titleCase = (s: string): string =>
  s
    .replace(/([A-Z])/g, ' $1')
    .replace(/^./, (c) => c.toUpperCase())
    .trim();
