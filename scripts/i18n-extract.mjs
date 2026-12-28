/**
 * Lists every text of the app, and what each language still lacks.
 *
 *   node scripts/i18n-extract.mjs            counts per language
 *   node scripts/i18n-extract.mjs --missing  writes locales/<lang>.missing.json
 *   node scripts/i18n-extract.mjs --prune    drops translations nobody uses any more
 */
import { existsSync, readFileSync, readdirSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import babel from '@babel/core';
import plugin from './i18n-plugin.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const LOCALES = path.join(ROOT, 'src', 'i18n', 'locales');

export function collect() {
  const found = new Map();
  for (const name of readdirSync(path.join(ROOT, 'src'), { recursive: true })) {
    if (!/\.tsx?$/.test(name) || name.endsWith('.d.ts')) continue;
    const filename = path.join(ROOT, 'src', name);
    babel.transformSync(readFileSync(filename, 'utf8'), {
      filename, configFile: false, babelrc: false, code: false,
      parserOpts: { plugins: name.endsWith('x') ? ['typescript', 'jsx'] : ['typescript'] },
      plugins: [[plugin, { onMessage: (key) => found.set(key, [...(found.get(key) ?? []), name.replaceAll('\\', '/')]) }]],
    });
  }
  return found;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const found = collect();
  console.log(`${found.size} texts, ${[...found.keys()].join('').length} characters`);
  for (const lang of ['es', 'pt', 'de', 'fr', 'zh']) {
    const file = path.join(LOCALES, `${lang}.json`);
    const have = existsSync(file) ? JSON.parse(readFileSync(file, 'utf8')) : {};
    const missing = [...found.keys()].filter((k) => !(k in have));
    const stale = Object.keys(have).filter((k) => !found.has(k));
    console.log(`${lang}: ${missing.length} missing, ${stale.length} unused`);
    if (process.argv.includes('--missing')) {
      writeFileSync(path.join(LOCALES, `${lang}.missing.json`),
        `${JSON.stringify(Object.fromEntries(missing.map((k) => [k, ''])), null, 1)}\n`);
    }
    if (process.argv.includes('--prune') && stale.length) {
      for (const k of stale) delete have[k];
      writeFileSync(file, `${JSON.stringify(have, null, 1)}\n`);
    }
  }
}
