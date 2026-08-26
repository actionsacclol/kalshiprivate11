import { existsSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { ensureVenv, run, VENV_PY, PY_DIR } from './python-utils.mjs';

ensureVenv();

console.log('>> Installing PyInstaller');
// Range, not an exact pin: an exact pin (==6.6.0) rotted out of PyPI for the CI
// runners' Python, failing the build. Any 6.x works for our usage.
run(VENV_PY, ['-m', 'pip', 'install', 'pyinstaller>=6.6,<7', '--disable-pip-version-check']);

console.log('>> Cleaning previous build');
for (const d of ['build', 'dist']) {
  const p = join(PY_DIR, d);
  if (existsSync(p)) {
    rmSync(p, { recursive: true, force: true });
  }
}

console.log('>> Running PyInstaller (this takes ~60s)');
run(VENV_PY, [
  '-m', 'PyInstaller',
  '--noconfirm',
  '--name', 'krypt-trader-backend',
  '--console',
  '--hidden-import', 'db',
  '--hidden-import', 'scanner',
  '--hidden-import', 'trader',
  '--hidden-import', 'kalshi_api',
  '--hidden-import', 'kalshi_auth',
  '--hidden-import', 'categorize',
  '--hidden-import', 'config',
  '--hidden-import', 'webhook',
  '--hidden-import', 'kalshi_ws',
  '--hidden-import', 'crypto15m',
  '--hidden-import', 'crypto15m_trader',
  '--hidden-import', 'crypto15m_record',
  '--hidden-import', 'backtest',
  // Currently caught by static analysis, but pinned explicitly so a future
  // lazy-import refactor can't silently drop them from the frozen bundle
  // (replay is ALREADY lazy-imported inside the backtest RPC handlers).
  '--hidden-import', 'spot_ws',
  '--hidden-import', 'cf_ws',
  '--hidden-import', 'indicators',
  '--hidden-import', 'replay',
  '--hidden-import', 'rules',
  // Lazy-imported inside the turbineLibrary RPC handler (+ crypto15m_backfill
  // is a standalone CLI, pinned so a packaged app can run/serve the library).
  '--hidden-import', 'turbine_import',
  '--hidden-import', 'turbine_backtest',
  '--hidden-import', 'crypto15m_backfill',
  '--hidden-import', 'coin_optimizer',
  '--hidden-import', 'strategy_generator',
  // User scripting platform (Scripts tab). script_backtest/script_docs are
  // lazy-imported inside RPC handlers; statistics is injected into every
  // sandboxed script's globals, so the frozen bundle must carry it even
  // though no module imports it statically.
  '--hidden-import', 'script_sandbox',
  '--hidden-import', 'script_engine',
  '--hidden-import', 'script_backtest',
  '--hidden-import', 'script_docs',
  '--hidden-import', 'statistics',
  // The imported strategy library is a data file, not a module — bundle it at
  // the root so turbine_import finds it under sys._MEIPASS in the frozen app.
  // PyInstaller's --add-data separator is OS-specific: ';' on Windows,
  // ':' on POSIX — the hardcoded ';' broke the Linux/macOS CI builds.
  '--add-data', `turbine_strategies.json${process.platform === 'win32' ? ';' : ':'}.`,
  // Manual terminal, cross-venue and the remote bots. Same reasoning as the
  // block above: static analysis finds them today (verified against
  // PyInstaller's modulegraph), but crossvenue and polymarket_public are
  // lazy-imported inside the crossVenue RPC handler and db/trader are
  // lazy-imported throughout terminal.py, so a refactor to a genuinely
  // dynamic import would drop them from the bundle without a build error.
  '--hidden-import', 'terminal',
  '--hidden-import', 'crossvenue',
  '--hidden-import', 'polymarket_public',
  '--hidden-import', 'remote',
  '--hidden-import', 'remote_discord',
  '--hidden-import', 'remote_telegram',
  // Log credential scrubbing. Same lazy-import reasoning as above, but the
  // failure mode is worse: every `import logscrub` in service.py sits in a
  // try/except that falls back to NO redaction, so a bundle missing this
  // module writes the Kalshi key, the RSA private key and both bot tokens
  // into backend.log silently — no error, no warning.
  '--hidden-import', 'logscrub',
  '--hidden-import', 'kalshi_perps_api',
  '--hidden-import', 'perps_ws',
  '--hidden-import', 'perps_farmer',
  '--collect-submodules', 'cryptography',
  '--collect-submodules', 'httpx',
  '--collect-submodules', 'websockets',
  'service.py',
]);

const out = join(PY_DIR, 'dist', 'krypt-trader-backend');
if (!existsSync(out)) {
  console.error('!! PyInstaller did not produce', out);
  process.exit(1);
}
console.log('>> OK \u2014 backend bundled at python/dist/krypt-trader-backend');
