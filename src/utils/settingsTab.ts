// Where the Settings page opens next. "Open Settings" under "follows no
// signals yet" landed on General, and the switches it had just named were two
// tabs over (seen 2026-12-26). A page asks once, Settings takes it once.
export type SettingsTab = 'general' | 'signals' | 'risk' | 'manual';

let next: SettingsTab | null = null;

export function openSettingsOn(tab: SettingsTab): void {
  next = tab;
}

export function takeSettingsTab(): SettingsTab {
  const tab = next ?? 'general';
  next = null;
  return tab;
}
