import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import i18n from './scripts/i18n-plugin.mjs';
import electron from 'vite-plugin-electron';
import rendererPlugin from 'vite-plugin-electron-renderer';
import path from 'node:path';


export default defineConfig({
  plugins: [
    react({ babel: { plugins: [i18n] } }),
    electron([
      {
        entry: 'electron/main.ts',
        vite: {
          build: {
            outDir: 'dist-electron',
            sourcemap: false,
            rollupOptions: {
              external: ['discord-rpc'],
            },
          },
        },
      },
      {
        entry: 'electron/preload.ts',
        onstart(options) {
          options.reload();
        },
        vite: { build: { outDir: 'dist-electron', sourcemap: false } },
      },
    ]),
    rendererPlugin(),
  ],
  resolve: {
    alias: {
      '@shared': path.resolve(__dirname, 'shared'), '@i18n': path.resolve(__dirname, 'src/i18n/index.ts'),
    },
  },
  server: {
    port: 5180,
    strictPort: true,
  },
  clearScreen: false,
});
