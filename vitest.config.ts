import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import i18n from './scripts/i18n-plugin.mjs';
import path from 'node:path';

/**
 * Unit tests for the TypeScript half.
 *
 * The python side has had a suite from the start; this half had none, and it
 * showed — an adversarial review found two real bugs in `usePoll` (a response
 * for the PREVIOUS ticker being committed as the new one's data, and the first
 * fetch after a deps change being silently dropped) that a test would have
 * caught immediately.
 *
 * Deliberately NOT an e2e runner: driving the real Electron app is already
 * covered by hand-run drivers. This is for the pure logic and the hooks, which
 * are fast, deterministic, and the part that quietly rots.
 */
export default defineConfig({
  plugins: [react({ babel: { plugins: [i18n] } })],
  resolve: {
    alias: { '@shared': path.resolve(__dirname, 'shared'), '@i18n': path.resolve(__dirname, 'src/i18n/index.ts') },
  },
  test: {
    environment: 'jsdom',
    include: ['test/**/*.test.{ts,tsx}'],
    globals: true,
    restoreMocks: true,
  },
});
