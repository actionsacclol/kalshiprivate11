import { useRef, useState } from 'react';
import { AlertTriangle } from 'lucide-react';
import type { TraderConfig } from '@shared/types';
import { DEFAULT_AGENT_ID } from '@shared/agents';
import { useToast } from '../../state/ToastProvider';
import { userMessage } from '../../utils/errors';
import { fmtUsd } from '../../utils/format';
import { agentsLiveOnProduction, currentCaps, liveAgents } from '../../utils/goLive';
import { armedEngines } from '../../utils/liveEngines';
import { GlassButton } from '../glass/GlassButton';

/**
 * Unmissable on purpose: a page that looked the same on paper and on real money
 * is how someone forgets which one they left it on. Nothing while agents cannot
 * spend.
 */
export function LiveBar({ config, onBackToPaper }: {
  config: Partial<TraderConfig> | null;
  /** Saves backToPaperPatch(). Rejects when it did not save. */
  onBackToPaper: () => Promise<void>;
}) {
  const toast = useToast();
  const [saving, setSaving] = useState(false);
  const sent = useRef(false);
  if (!agentsLiveOnProduction(config)) return null;

  // The same arm the sidebar status and the Go live confirm read, so the bar
  // never disagrees with them about whether an agent can reach the app.
  const armed = armedEngines(config).some((e) => e.id === 'agents');
  // Without the server, Autopilot's own agent is the only one that can spend.
  const names = liveAgents(config)
    .filter((a) => !armed || config?.mcpEnabled || a.id === (config?.autopilotAgentId || DEFAULT_AGENT_ID))
    .map((a) => a.name).join(', ');

  const back = async (): Promise<void> => {
    if (sent.current) return;
    sent.current = true;
    setSaving(true);
    try {
      await onBackToPaper();
    } catch (e) {
      // Silence here would read as "back on paper" while real orders go on.
      toast.push(`Agents may still be LIVE. ${userMessage(e)}`, 'error', 15_000);
    } finally {
      sent.current = false;
      setSaving(false);
    }
  };

  return (
    <div
      className="mb-4 flex flex-wrap items-center gap-3 rounded-lg border border-krypt-loss/60 bg-krypt-loss/15 px-4 py-3"
      data-qa="live-bar"
    >
      <AlertTriangle className="h-5 w-5 shrink-0 text-krypt-loss" />
      <div className="min-w-0 flex-1">
        <div className="text-sm font-semibold text-white">LIVE: agents can spend real money</div>
        {armed ? (
          <div className="text-xs text-white/70">
            <span>{names}. Up to {fmtUsd(currentCaps(config).mcpDailySpendUsd)} a day.</span>{' '}
            <span>{config?.mcpLiveApproval === false ? 'Orders are sent without asking you.' : 'Each order waits for your OK.'}</span>
            {config?.autopilotEnabled && <>{' '}<span>Autopilot is on.</span></>}
          </div>
        ) : (
          <div className="text-xs text-white/70">
            {names}. Nothing is connected right now, but the first AI you connect can spend.
          </div>
        )}
      </div>
      <GlassButton onClick={() => void back()} disabled={saving} data-qa="live-bar-back-to-paper">
        Back to paper
      </GlassButton>
    </div>
  );
}
