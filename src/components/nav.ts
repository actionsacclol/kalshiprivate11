import {
  Bitcoin, Bot, CircleHelp, Code2, LayoutDashboard, Settings, Terminal, Zap,
} from 'lucide-react';
import type { ComponentType } from 'react';
import type { PageId } from '../state/lastPage';

/**
 * The app's navigation: eight sections, each holding one or more pages shown
 * as tabs. Page names are what the rest of the app's copy points at ("on the
 * API Keys page"), so they live on as tab labels.
 *
 * The order is the argument: agents, whose forecasts are scored against the
 * market, the strategies you make and test yourself, and the manual terminal
 * come before the bundled bot, which has no proven edge.
 */
export interface NavPage { id: PageId; label: string }
export interface NavSection {
  id: string;
  label: string;
  icon: ComponentType<{ className?: string }>;
  /** The first page is where the section opens. */
  pages: NavPage[];
}

export const NAV_SECTIONS: NavSection[] = [
  { id: 'dashboard', label: 'Dashboard', icon: LayoutDashboard, pages: [{ id: 'dashboard', label: 'Dashboard' }] },
  { id: 'agents', label: 'AI Agents', icon: Bot, pages: [
    { id: 'aiAgents', label: 'AI Agents' },
    { id: 'visualizer', label: 'Agent Hub' },
  ] },
  { id: 'scripts', label: 'Strategies', icon: Code2, pages: [
    { id: 'scripts', label: 'Strategies' },
    { id: 'backtest', label: 'Backtest' },
    { id: 'brain', label: 'Brain' },
  ] },
  { id: 'terminal', label: 'Terminal', icon: Terminal, pages: [
    { id: 'terminal', label: 'Terminal' },
    { id: 'terminalPortfolio', label: 'My Book' },
  ] },
  { id: 'bot', label: 'Bot', icon: Zap, pages: [
    { id: 'positions', label: 'Positions' },
    { id: 'signals', label: 'Signals' },
    { id: 'history', label: 'History' },
    { id: 'strategies', label: 'Saved setups' },
  ] },
  { id: 'crypto', label: 'Crypto', icon: Bitcoin, pages: [
    { id: 'crypto15m', label: '15m Crypto' },
    { id: 'perps', label: 'Perpetuals' },
  ] },
  { id: 'settings', label: 'Settings', icon: Settings, pages: [
    { id: 'settings', label: 'Settings' },
    { id: 'api', label: 'API Keys' },
    { id: 'remote', label: 'Remote' },
    { id: 'privacy', label: 'Privacy & logs' },
  ] },
  { id: 'help', label: 'Help', icon: CircleHelp, pages: [{ id: 'guide', label: 'Help' }] },
];

export function sectionOf(page: PageId): NavSection {
  return NAV_SECTIONS.find((s) => s.pages.some((p) => p.id === page)) ?? NAV_SECTIONS[0];
}
