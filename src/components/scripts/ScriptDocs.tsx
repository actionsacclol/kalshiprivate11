import { BookOpen } from 'lucide-react';
import type { ScriptApiDocs } from '@shared/types';

export function ScriptDocs({ docs }: { docs: ScriptApiDocs | null }) {
  if (!docs) {
    return <div className="rounded-lg border border-krypt-border p-6 text-center text-xs text-krypt-dim">Loading the API reference…</div>;
  }
  return (
    <div className="max-h-[420px] space-y-3 overflow-y-auto rounded-lg border border-krypt-border bg-krypt-void/40 p-4">
      <div className="flex items-center gap-2 text-sm font-semibold text-white">
        <BookOpen className="h-4 w-4 text-krypt-accent" /> Script API
        <span className="text-xs font-normal text-krypt-dim">
          — generated live from the engine; always current
        </span>
      </div>
      <pre className="whitespace-pre-wrap rounded-lg bg-krypt-surface2/50 p-3 font-mono text-xs leading-relaxed text-krypt-muted">
        {docs.contract}
      </pre>

      <div className="text-xs font-semibold first-letter:uppercase text-krypt-muted">
        ctx fields ({docs.fields.length})
      </div>
      <table className="w-full text-left text-xs">
        <tbody>
          {docs.fields.map((f) => (
            <tr key={f.name} className="border-t border-krypt-border align-top">
              <td className="whitespace-nowrap py-1 pr-3 font-mono text-krypt-accent">ctx["{f.name}"]</td>
              <td className="py-1 pr-3 text-krypt-muted">{f.doc}</td>
              <td className="py-1">
                {f.backtestable
                  ? <span className="rounded bg-krypt-win/10 px-1.5 py-0.5 text-xs capitalize text-krypt-win">backtestable</span>
                  : <span className="rounded bg-krypt-warn/10 px-1.5 py-0.5 text-xs capitalize text-krypt-warn">live-only</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>

      <div className="text-xs font-semibold first-letter:uppercase text-krypt-muted">Allowed builtins (sandboxed)</div>
      <div className="flex flex-wrap gap-1">
        {docs.builtins.map((b) => (
          <span key={b} className="rounded bg-krypt-surface2 px-1.5 py-0.5 font-mono text-xs text-krypt-dim">{b}</span>
        ))}
      </div>

      <div className="text-xs font-semibold first-letter:uppercase text-krypt-muted">Safety rails (current values)</div>
      <div className="text-xs text-krypt-muted">
        Max entry <b className="text-white">{docs.rails.maxEntryCents}¢</b> · max order{' '}
        <b className="text-white">{docs.rails.maxContracts}</b> contracts · max open/script{' '}
        <b className="text-white">{docs.rails.maxOpen}</b> · daily loss stop{' '}
        <b className="text-white">${docs.rails.dailyLossUsd}</b> · default size{' '}
        <b className="text-white">{docs.rails.defaultOrderSize}</b> contracts.
        Rails apply to every script, trusted included.
      </div>
    </div>
  );
}
