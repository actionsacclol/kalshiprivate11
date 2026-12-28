import { useEffect, useState } from 'react';
import { Bot, CheckCircle2, ClipboardCopy, FileDown, Play, X } from 'lucide-react';
import { useToast } from '../../state/ToastProvider';
import { userMessage } from '../../utils/errors';
import { DialogShell } from '../common';

/** The script in an AI's reply: its code block, or the whole reply when the
 *  reply is code and nothing else. Null when there is no code in it: a chat
 *  that answered in a paragraph was being saved as a strategy. */
export function codeIn(reply: string): string | null {
  const blocks = [...reply.matchAll(/```[a-zA-Z]*[ \t]*\r?\n?([\s\S]*?)```/g)].map((m) => m[1].trim());
  const isScript = (s: string): boolean => /^def \w+\(/m.test(s);
  const code = blocks.find(isScript) ?? (blocks.length === 0 && isScript(reply) ? reply.trim() : null);
  return code ? `${code}\n` : null;
}

/** Any AI chat as a strategy writer: copy what it has to know, paste its answer. */
export function AiPack({ busy, onCode, onClose }: {
  busy: boolean; onCode: (code: string) => Promise<void>; onClose: () => void;
}) {
  const toast = useToast();
  const [text, setText] = useState<string | null>(null);
  const [reply, setReply] = useState('');

  useEffect(() => {
    window.krypt.scripts.contextPack().then((r) => setText(r.text), (e) => toast.error(userMessage(e)));
  }, [toast]);

  const copy = async () => {
    if (!text) return;
    await navigator.clipboard.writeText(text);
    toast.success('Copied. Paste it into any AI chat.');
  };

  const take = async () => {
    const code = codeIn(reply);
    if (!code) {
      toast.error('That reply has no strategy code in it. Ask the AI to answer with only the code block, then paste that.');
      return;
    }
    await onCode(code);
  };

  return (
    <DialogShell onClose={onClose} maxWidth="max-w-2xl">
      <div className="flex max-h-[80vh] flex-col">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Bot className="h-4 w-4 text-krypt-accent" />
            <h3 className="text-sm font-semibold text-white">Make one with AI</h3>
          </div>
          <button onClick={onClose} className="text-krypt-dim hover:text-white" title="Close"><X className="h-4 w-4" /></button>
        </div>
        <p className="mt-2 text-xs leading-relaxed text-krypt-dim">
          1. Copy the instructions. 2. Paste them into <b className="text-white">any</b> AI chat (ChatGPT, Claude,
          Gemini…) and say what the strategy should do. 3. Paste its answer below. It is checked, then opened so
          you can test it. These strategies trade the 15-minute crypto Up/Down markets.
        </p>
        <div className="mt-3 flex items-center gap-2">
          <button
            onClick={() => void copy()}
            disabled={!text}
            className="krypt-btn-primary inline-flex items-center gap-2 text-xs disabled:opacity-50"
          >
            <ClipboardCopy className="h-3.5 w-3.5" />
            {text ? 'Copy the instructions' : 'Generating…'}
          </button>
          <button
            onClick={() => {
              void window.krypt.scripts.exportPack().then((r) => {
                if (r.ok) toast.success('Saved — the file window should pop up.');
                else if (r.message !== 'canceled') toast.error(r.message || 'Export failed');
              });
            }}
            disabled={!text}
            className="krypt-btn-default inline-flex items-center gap-2 text-xs disabled:opacity-50"
            title="For AI apps that take a file"
          >
            <FileDown className="h-3.5 w-3.5" /> Save as a file
          </button>
          {text && (
            <span className="inline-flex items-center gap-1 text-xs text-krypt-win">
              <CheckCircle2 className="h-3.5 w-3.5" /> Ready
            </span>
          )}
        </div>
        <div className="mt-3 min-h-0 flex-1 overflow-y-auto rounded-lg border border-krypt-border bg-krypt-void/50 p-3 font-mono text-xs leading-relaxed text-krypt-dim whitespace-pre-wrap">
          {text ? `${text.slice(0, 2500)}\n…` : 'Putting it together…'}
        </div>
        <div className="mt-3">
          <div className="text-xs font-semibold first-letter:uppercase text-krypt-muted">Paste the AI's reply</div>
          <textarea
            value={reply}
            onChange={(e) => setReply(e.target.value)}
            placeholder={'Paste the AI response here (the ```python block is extracted automatically)…'}
            className="krypt-input mt-1.5 h-24 w-full resize-none font-mono text-xs"
          />
          <div className="mt-2 flex justify-end">
            <button
              onClick={() => void take()}
              disabled={!reply.trim() || busy}
              className="krypt-btn-primary inline-flex items-center gap-2 text-xs disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" /> Add this strategy
            </button>
          </div>
        </div>
      </div>
    </DialogShell>
  );
}
