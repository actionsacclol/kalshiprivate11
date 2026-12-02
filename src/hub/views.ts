import { createElement, lazy, type ComponentType } from 'react';
import { Gavel, Orbit, Rocket } from 'lucide-react';
import { ErrorBoundary, SceneCrash } from '../components/ErrorBoundary';

// The Agent Hub's scene registry. Adding a scene is one entry here: a lazy
// import keeps its three.js (or whatever it needs) out of the startup bundle
// until someone actually picks it. Deliberately three.js-free itself — the
// Visualizer page imports this file eagerly.

export type HubViewId = 'spaceship' | 'council' | 'orbital';

export interface HubView {
  id: HubViewId;
  label: string;
  icon: ComponentType<{ className?: string }>;
  /** The page subtitle while this scene is showing. */
  blurb: string;
  /** Lazy, and inside its own error boundary (see `guarded`). */
  scene: ComponentType;
}

/** A lazy scene inside its own error boundary. A scene can fail in ways the
 *  rest of the page can't: no WebGL (a blocklisted GPU, remote desktop), a
 *  lost context, a chunk that failed to load, a throw in an engine call. Any
 *  of them used to unmount the whole app; now the frame says "3D view
 *  unavailable" and the pots and charts below keep working. The boundary sits
 *  inside the page's Suspense, so loading still shows the page's placeholder. */
export function guarded(load: () => Promise<{ default: ComponentType }>): ComponentType {
  const Scene = lazy(load);
  return function GuardedScene() {
    return createElement(ErrorBoundary, {
      fallback: (error: Error, reset: () => void) => createElement(SceneCrash, { error, onRetry: reset }),
      children: createElement(Scene),
    });
  };
}

export const HUB_VIEWS: HubView[] = [
  {
    id: 'spaceship', label: 'Spaceship', icon: Rocket, scene: guarded(() => import('./SpaceshipView')),
    blurb: 'What really happens, staged live: each AI agent you connect walks to the room of every real tool call it makes, beside the bot crew’s signals, backtests, orders and wins. Idle when nothing is.',
  },
  {
    id: 'council', label: 'The Council', icon: Gavel, scene: guarded(() => import('./CouncilView')),
    blurb: 'Your real forecasters take the seats: their own fair values on each market they called, scored against the price. Under two, six trading emotions argue the bot’s signals instead.',
  },
  {
    id: 'orbital', label: 'Orbital', icon: Orbit, scene: guarded(() => import('./OrbitalView')),
    blurb: 'Every signal the bot sees arrives as a comet; every trade it takes orbits on its price lane until it settles.',
  },
];

const KEY = 'krypt.agentHub.view';

export function loadHubView(): HubViewId {
  try {
    const v = window.localStorage.getItem(KEY);
    if (v && HUB_VIEWS.some((x) => x.id === v)) return v as HubViewId;
  } catch { /* storage blocked: fall back to the default */ }
  return 'spaceship';
}

export function saveHubView(id: HubViewId): void {
  try { window.localStorage.setItem(KEY, id); } catch { /* a remembered tab is a convenience, never required */ }
}
