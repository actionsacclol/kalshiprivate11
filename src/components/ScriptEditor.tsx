import { useEffect, useRef } from 'react';
import { EditorView, keymap } from '@codemirror/view';
import { EditorState } from '@codemirror/state';
import { indentWithTab } from '@codemirror/commands';
import { basicSetup } from 'codemirror';
import { python } from '@codemirror/lang-python';
import { HighlightStyle, syntaxHighlighting } from '@codemirror/language';
import { tags as t } from '@lezer/highlight';

// basicSetup's own colours are for a white page: dark blue keywords and dark
// red strings, close to unreadable on this background.
const kryptHighlight = HighlightStyle.define([
  { tag: t.comment, color: '#7C818A' },
  { tag: [t.keyword, t.operatorKeyword, t.controlKeyword, t.definitionKeyword], color: '#C084FC' },
  { tag: [t.string, t.special(t.string)], color: '#C3A56B' },
  { tag: [t.number, t.bool, t.null], color: '#7FC8B0' },
  { tag: [t.function(t.definition(t.variableName)), t.className], color: '#FFFFFF' },
]);

// Krypt-toned CodeMirror theme: fully self-contained (CSP forbids CDN/fonts),
// matched to the tailwind krypt-* palette used everywhere else.
const kryptTheme = EditorView.theme(
  {
    '&': {
      backgroundColor: 'transparent',
      color: '#e5e7eb',
      fontSize: '12.5px',
      height: '100%',
    },
    '.cm-content': {
      fontFamily: "'JetBrains Mono', ui-monospace, monospace",
      caretColor: '#A855F7',
    },
    '.cm-cursor, .cm-dropCursor': { borderLeftColor: '#A855F7' },
    '&.cm-focused': { outline: 'none' },
    '.cm-gutters': {
      backgroundColor: 'transparent',
      color: 'rgba(148,163,184,0.45)',
      border: 'none',
    },
    '.cm-activeLine': { backgroundColor: 'rgba(255,255,255,0.03)' },
    '.cm-activeLineGutter': { backgroundColor: 'rgba(255,255,255,0.04)' },
    '.cm-selectionBackground, &.cm-focused .cm-selectionBackground': {
      backgroundColor: 'rgba(168,85,247,0.25) !important',
    },
    '.cm-matchingBracket': { backgroundColor: 'rgba(168,85,247,0.3)' },
  },
  { dark: true },
);

export function ScriptEditor({
  value, onChange, readOnly = false,
}: {
  value: string;
  onChange: (code: string) => void;
  readOnly?: boolean;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | null>(null);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  useEffect(() => {
    if (!hostRef.current) return;
    const view = new EditorView({
      parent: hostRef.current,
      state: EditorState.create({
        doc: value,
        extensions: [
          basicSetup,
          python(),
          kryptTheme,
          syntaxHighlighting(kryptHighlight),
          keymap.of([indentWithTab]),
          EditorState.readOnly.of(readOnly),
          EditorView.updateListener.of((u) => {
            if (u.docChanged) onChangeRef.current(u.state.doc.toString());
          }),
        ],
      }),
    });
    viewRef.current = view;
    return () => {
      view.destroy();
      viewRef.current = null;
    };
    // Recreate only when readOnly flips — `value` sync is handled below so
    // typing doesn't rebuild the editor on every keystroke.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [readOnly]);

  // External value swap (selecting another script) — replace the doc.
  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    const cur = view.state.doc.toString();
    if (cur !== value) {
      view.dispatch({ changes: { from: 0, to: cur.length, insert: value } });
    }
  }, [value]);

  return (
    <div
      ref={hostRef}
      className="h-full min-h-[280px] overflow-auto rounded-lg border border-krypt-border bg-krypt-void/50 [&_.cm-editor]:h-full"
    />
  );
}
