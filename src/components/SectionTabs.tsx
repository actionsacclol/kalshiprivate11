import { cls } from '../utils/format';
import type { PageId } from '../state/lastPage';
import { sectionOf } from './nav';

/** The pages of the current section. Nothing for a one-page section. */
export function SectionTabs({ page, setPage }: { page: PageId; setPage: (p: PageId) => void }) {
  const { label, pages } = sectionOf(page);
  if (pages.length < 2) return null;
  return (
    <nav aria-label={`${label} pages`} className="flex shrink-0 gap-5 border-b border-krypt-border px-6">
      {pages.map((p) => (
        <button
          key={p.id}
          onClick={() => setPage(p.id)}
          aria-current={p.id === page ? 'page' : undefined}
          className={cls(
            '-mb-px whitespace-nowrap border-b-2 py-2.5 text-sm transition-colors',
            p.id === page
              ? 'border-krypt-accent text-white'
              : 'border-transparent text-krypt-muted hover:text-white',
          )}
        >
          {p.label}
        </button>
      ))}
    </nav>
  );
}
