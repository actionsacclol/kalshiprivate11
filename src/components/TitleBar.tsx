import { GlassPanel } from './glass/GlassPanel';
import { GLASS_TINTS } from './glass/glassPresets';
import { useEffect, useState } from 'react';
import { Info, Minus, Power, Square, Copy as Restore, X } from 'lucide-react';
import { useApp } from '../state/AppStateProvider';
import { useGuide } from './tour/useTour';

export function TitleBar() {
  const { appVersion } = useApp();
  const { startTour } = useGuide();
  const [maxed, setMaxed] = useState(false);

  useEffect(() => {
    let mounted = true;
    void window.krypt.window.isMaximized().then((m) => {
      if (mounted) setMaxed(m);
    });
    const off = window.krypt.window.onMaximizeChange((m) => setMaxed(m));
    return () => {
      mounted = false;
      off();
    };
  }, []);

  return (
    <GlassPanel
      preset="chrome"
      display="flex"
      tint={GLASS_TINTS.chrome}
      className="titlebar-drag relative z-30 h-9 shrink-0 select-none items-center justify-between border-b border-krypt-border px-3"
    >
      <div className="flex items-center gap-3">
        <span className="text-xs text-krypt-muted">Krypt Trader{appVersion && ` ${appVersion}`}</span>
        {/* The whole bar is a window drag region, which would eat the click. */}
        <button
          type="button"
          onClick={startTour}
          data-tour="tour-info"
          aria-label="Show the app tour"
          title="Show the app tour"
          className="titlebar-no-drag -ml-1 grid h-6 w-6 place-items-center rounded-full text-krypt-muted transition-colors hover:bg-white/[0.08] hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-krypt-accent/70"
        >
          <Info className="h-3.5 w-3.5" />
        </button>
      </div>

      <div className="titlebar-no-drag flex items-center">
        {/* The X only hides the window (the app keeps running in the tray,
            trading included), so the real Quit sits here too — before, it
            lived only in the tray icon's right-click menu. */}
        <button
          onClick={() => void window.krypt.app.quit?.()}
          aria-label="Quit Krypt Trader"
          title="Quit Krypt Trader — stops the app and everything it is running"
          data-testid="titlebar-quit"
          className="mr-1 flex h-9 items-center gap-1 px-2 text-xs text-krypt-muted transition-colors hover:bg-white/[0.07] hover:text-white"
        >
          <Power className="h-3.5 w-3.5" /> Quit
        </button>
        <button
          onClick={() => window.krypt.window.minimize()}
          aria-label="Minimize"
          className="grid h-9 w-11 place-items-center text-krypt-muted transition-colors hover:bg-white/[0.07] hover:text-white"
        >
          <Minus className="h-3.5 w-3.5" />
        </button>
        <button
          onClick={() => window.krypt.window.maximize()}
          aria-label={maxed ? 'Restore' : 'Maximize'}
          className="grid h-9 w-11 place-items-center text-krypt-muted transition-colors hover:bg-white/[0.07] hover:text-white"
        >
          {maxed ? <Restore className="h-3 w-3" /> : <Square className="h-3 w-3" />}
        </button>
        <button
          onClick={() => window.krypt.window.close()}
          aria-label="Close to tray"
          title="Close to tray — Krypt Trader keeps running in the background. Use Quit to stop it."
          className="grid h-9 w-11 place-items-center text-krypt-muted hover:bg-krypt-loss hover:text-white"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
    </GlassPanel>
  );
}
