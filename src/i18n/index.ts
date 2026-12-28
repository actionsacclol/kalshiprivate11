import { Fragment, createElement, type ReactNode } from 'react';

/**
 * The app's languages. scripts/i18n-plugin.mjs turns the English text in the
 * source into the t() and tx() calls below while the app is built, so pages are
 * written in plain English and never call these themselves.
 *
 * English is the key. A text without a translation (new, or sent by the trading
 * engine) shows in English, never as an empty space or an id.
 */
export const LANGUAGES = [
  { code: 'en', name: 'English' },
  { code: 'es', name: 'Español' },
  { code: 'pt', name: 'Português' },
  { code: 'de', name: 'Deutsch' },
  { code: 'fr', name: 'Français' },
  { code: 'zh', name: '简体中文' },
] as const;
export type Language = (typeof LANGUAGES)[number]['code'];

export const LANGUAGE_KEY = 'krypt.language';

const isLanguage = (v: unknown): v is Language => LANGUAGES.some((l) => l.code === v);

/** What the user picked, or null to follow Windows. */
export function chosenLanguage(): Language | null {
  try {
    const v = window.localStorage.getItem(LANGUAGE_KEY);
    return isLanguage(v) ? v : null;
  } catch { return null; }
}

/** The first system language we speak. Traditional Chinese readers get English:
 *  the only Chinese here is Simplified. */
export function systemLanguage(langs: readonly string[] = navigator.languages ?? []): Language {
  for (const tag of langs) {
    if (/^zh\b.*\b(hant|tw|hk|mo)\b/i.test(tag)) continue;
    const base = tag.slice(0, 2).toLowerCase();
    if (isLanguage(base)) return base;
  }
  return 'en';
}

let texts: Record<string, string> = {};

/** Must finish before any page is imported: many labels are read just once. */
export async function loadLanguage(): Promise<void> {
  const lang = chosenLanguage() ?? systemLanguage();
  try {
    texts = await TEXTS[lang]();
    document.documentElement.lang = lang === 'zh' ? 'zh-CN' : lang;
  } catch {
    texts = {};          // a broken language file must not keep the app shut
  }
}

type Texts = Record<string, string>;
const TEXTS: Record<Language, () => Promise<Texts>> = {
  en: async () => ({}),
  es: async () => (await import('./locales/es.json')).default,
  pt: async () => (await import('./locales/pt.json')).default,
  de: async () => (await import('./locales/de.json')).default,
  fr: async () => (await import('./locales/fr.json')).default,
  zh: async () => (await import('./locales/zh.json')).default,
};

/** Reloads the window: the engine runs in its own process and keeps trading. */
export function setLanguage(lang: Language | null): void {
  try {
    if (lang) window.localStorage.setItem(LANGUAGE_KEY, lang);
    else window.localStorage.removeItem(LANGUAGE_KEY);
  } catch { return; }
  window.location.reload();
}

/** For tests. */
export function putTexts(next: Texts): void { texts = next; }

const lookup = (key: string): string => (Object.hasOwn(texts, key) && texts[key]) || key;

/** A text with its values filled in. {s1} is an English plural ending. */
export function t(key: string, args: unknown[] = []): string {
  const s = lookup(key);
  return args.length ? s.replace(/\{s?(\d+)\}/g, (_m, i) => String(args[Number(i)])) : s;
}

type Wrap = (inner: ReactNode) => ReactNode;

/** The same for text holding elements: <0>bold</0> goes through args[0]. */
export function tx(key: string, args: unknown[]): ReactNode {
  const render = (s: string): ReactNode => {
    const out: ReactNode[] = [];
    const token = /<(\d+)>([\s\S]*?)<\/\1>|\{s?(\d+)\}/g;
    let at = 0;
    for (let m = token.exec(s); m; m = token.exec(s)) {
      if (m.index > at) out.push(s.slice(at, m.index));
      out.push(m[1] !== undefined ? (args[Number(m[1])] as Wrap)(render(m[2])) : args[Number(m[3])] as ReactNode);
      at = m.index + m[0].length;
    }
    if (at < s.length) out.push(s.slice(at));
    return createElement(Fragment, null, ...out);
  };
  return render(lookup(key));
}
