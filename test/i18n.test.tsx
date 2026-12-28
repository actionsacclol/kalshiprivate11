// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import path from 'node:path';
import babel from '@babel/core';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import plugin from '../scripts/i18n-plugin.mjs';
import { LANGUAGES, putTexts, systemLanguage, t, tx } from '../src/i18n';
import { SectionTabs } from '../src/components/SectionTabs';

const keysOf = (source: string): string[] => {
  const keys: string[] = [];
  babel.transformSync(source, {
    filename: '/app/src/x.tsx', configFile: false, babelrc: false,
    parserOpts: { plugins: ['typescript', 'jsx'] },
    plugins: [[plugin, { onMessage: (k: string) => keys.push(k) }]],
  });
  return keys;
};

afterEach(() => { cleanup(); putTexts({}); });

describe('finding the texts', () => {
  it('keeps a sentence whole, with its bold words and values inside', () => {
    expect(keysOf('const a = <p><Icon /> You got <b>{n}</b> of <b>them all</b> back.</p>;'))
      .toEqual(['You got {0} of <1>them all</1> back.']);
    expect(keysOf("const a = <p>{n} trade{n === 1 ? '' : 's'} {busy ? 'Hide' : 'Show'}</p>;"))
      .toEqual(['Hide', 'Show', '{0} trade{s1} {2}']);
  });

  it('leaves code, comparisons and typed words alone', () => {
    expect(keysOf(`
      if (phrase !== 'RESET' || kind === 'Not Found here') x('text-sm');
      const a = <div className="Big text here" id="Some id here" data-x="Some x here">RESET</div>;
      const m = { prompt: 'Ask the model to do something.' };
      new RegExp('abc'); cls('Not a text here');
    `)).toEqual([]);
  });
});

describe('showing them', () => {
  it('puts values and bold words where the language wants them', () => {
    putTexts({ 'Buy <0>{1}</0> now': 'Jetzt <0>{1}</0> kaufen', '{0} run{s1}': 'Läufe: {0}' });
    render(<p>{tx('Buy <0>{1}</0> now', [(c: React.ReactNode) => <b>{c}</b>, 5])}</p>);
    expect(screen.getByText('5').tagName).toBe('B');
    expect(document.body.textContent).toBe('Jetzt 5 kaufen');
    expect(t('{0} run{s1}', [3, 's'])).toBe('Läufe: 3');
  });

  it('falls back to English', () => {
    expect(t('{0} run{s1}', [3, 's'])).toBe('3 runs');
    expect(t('constructor')).toBe('constructor');
  });

  it('translates what is on a page', () => {
    putTexts({ '{0} pages': 'Seiten: {0}' });
    render(<SectionTabs page="positions" setPage={() => {}} />);
    expect(screen.getByRole('navigation').getAttribute('aria-label')).toMatch(/^Seiten: /);
  });

  it('picks the first system language it speaks', () => {
    expect(systemLanguage(['ja-JP', 'pt-PT', 'en-US'])).toBe('pt');
    expect(systemLanguage(['zh-CN'])).toBe('zh');
    expect(systemLanguage(['zh-Hant-TW', 'en-US'])).toBe('en');
    expect(systemLanguage(['ja-JP'])).toBe('en');
  });
});

describe('the language files', () => {
  const tokens = (s: string) => (s.match(/<\/?\d+>|\{\d+\}/g) ?? []).sort().join(' ');
  for (const { code } of LANGUAGES.filter((l) => l.code !== 'en')) {
    it(`${code} keeps every value and tag`, () => {
      const texts = JSON.parse(readFileSync(path.resolve(__dirname, `../src/i18n/locales/${code}.json`), 'utf8'));
      for (const [en, own] of Object.entries<string>(texts)) {
        expect(tokens(own), en).toBe(tokens(en));
        for (const mark of own.match(/\{s\d+\}/g) ?? []) expect(en).toContain(mark);
      }
    });
  }
});
