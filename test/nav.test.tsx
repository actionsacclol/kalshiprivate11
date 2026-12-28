import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { NAV_SECTIONS, sectionOf } from '../src/components/nav';
import { SectionTabs } from '../src/components/SectionTabs';
import { LAST_PAGE_KEY, PAGE_IDS, loadLastPage, toPageId } from '../src/state/lastPage';

/** Eighteen pages behind eight sidebar items: a page left out of the nav
 *  would still open from a link, and could never be found again. */
describe('navigation', () => {
  it('reaches every page exactly once', () => {
    const listed = NAV_SECTIONS.flatMap((s) => s.pages.map((p) => p.id));
    expect([...listed].sort()).toEqual([...PAGE_IDS].sort());
  });

  it('opens a page that was merged where it lives now', () => {
    expect(toPageId('profiles')).toBe('strategies');
    expect(toPageId('about')).toBe('guide');
    expect(toPageId('constructor')).toBeNull();
    window.localStorage.setItem(LAST_PAGE_KEY, 'logs');
    expect(loadLastPage()).toBe('privacy');
    window.localStorage.removeItem(LAST_PAGE_KEY);
  });

  it('finds the section a page belongs to', () => {
    expect(sectionOf('api').id).toBe('settings');
    expect(sectionOf('perps').id).toBe('crypto');
  });

  it('shows the section as tabs, marks the current page and opens the others', () => {
    const setPage = vi.fn();
    render(<SectionTabs page="positions" setPage={setPage} />);
    expect(screen.getByText('Positions').getAttribute('aria-current')).toBe('page');
    fireEvent.click(screen.getByText('History'));
    expect(setPage).toHaveBeenCalledWith('history');
  });

  it('shows no tabs for a one-page section', () => {
    const { container } = render(<SectionTabs page="dashboard" setPage={() => {}} />);
    expect(container.firstChild).toBeNull();
  });
});
