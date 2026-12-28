export default {
  content: ['./index.html', './src/**/*.{ts,tsx,html}'],
  theme: {
    extend: {
      colors: {
        krypt: {
          black: '#000000',
          void: '#0A0A0F',
          // Translucent: the app sits on a moving backdrop (GlassBackdrop) and an
          // opaque surface is a hole in it. Tables and number tiles are the
          // exception, see `.krypt-flat` and `.krypt-table`.
          surface: 'rgb(17 17 26 / 0.86)',
          surface2: 'rgb(28 27 42 / 0.74)',
          border: 'rgba(255,255,255,0.08)',
          borderHi: 'rgba(255,255,255,0.16)',
          muted: '#A0A4AB',
          dim: '#7C818A',
          // The one accent: selection, links, focus. Never money.
          accent: '#A855F7',
          // Green and red mean money or health, nothing else.
          win: '#2EBD85',
          loss: '#F6465D',
          warn: '#E5A93B',
        },
      },
      fontFamily: {
        sans: ['"Segoe UI Variable Text"', '"Segoe UI"', 'system-ui', '-apple-system', 'sans-serif'],
        mono: ['"JetBrains Mono"', 'Menlo', 'monospace'],
      },
    },
  },
  plugins: [],
};
