import { createElement, lazy, type ComponentType } from 'react';
import { ErrorBoundary, SceneCrash } from '../components/ErrorBoundary';

// The Agent Hub's scene. A lazy import keeps three.js out of the startup bundle
// until someone opens the page; this file is deliberately three.js-free itself,
// because the Visualizer page imports it eagerly.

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

export const SpaceshipScene = guarded(() => import('./SpaceshipView'));
