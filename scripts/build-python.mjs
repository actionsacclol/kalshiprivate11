import { spawnSync } from 'node:child_process';
import { existsSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { ensureVenv, run, VENV_PY, PY_DIR } from './python-utils.mjs';

ensureVenv();

// Python 3.15 is past what the bundle has been proven on. Its pip picks
// cryptography's new `abi3t` wheel, whose _rust.pyd links python3t.dll --
// a DLL PyInstaller can't resolve -- so the frozen backend fails to import
// cryptography at all ("DLL load failed while importing _rust"). Say that
// here, not as a selftest traceback after a minute of freezing. Lift the
// ceiling once a 3.15 build passes --selftest.
const pyVer = spawnSync(VENV_PY, ['-c', 'import sys; print("%d.%d" % sys.version_info[:2])'], {
  encoding: 'utf8', windowsHide: true,
}).stdout?.trim();
const [pyMaj, pyMin] = (pyVer || '0.0').split('.').map(Number);
if (pyMaj !== 3 || pyMin < 10 || pyMin > 14) {
  console.error(
    `!! python/.venv is Python ${pyVer || '?'}; the packaged backend is built with 3.10-3.14.\n` +
    '!! Delete python/.venv and rerun with a supported Python (set KRYPT_PYTHON\n' +
    '!! to its path if another version is first on PATH / newest for `py -3`).',
  );
  process.exit(1);
}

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
  '--hidden-import', 'price_tape',
  '--hidden-import', 'market_history',
  '--hidden-import', 'reality_check',
  '--hidden-import', 'latency',
  '--hidden-import', 'poll_clock',
  '--hidden-import', 'public_prints',
  '--hidden-import', 'heavy_jobs',
  '--hidden-import', 'backtest',
  // Currently caught by static analysis, but pinned explicitly so a future
  // lazy-import refactor can't silently drop them from the frozen bundle
  // (replay is ALREADY lazy-imported inside the backtest RPC handlers).
  '--hidden-import', 'spot_ws',
  '--hidden-import', 'cf_ws',
  '--hidden-import', 'kalshi_index',
  '--hidden-import', 'kalshi_fees',
  '--hidden-import', 'outside_data',
  // Lazy-imported inside the script backtest RPC handler.
  '--hidden-import', 'backtest_tries',
  '--hidden-import', 'brain',
  '--hidden-import', 'indicators',
  '--hidden-import', 'replay',
  // replay imports it at module level today; pinned because replay itself
  // is lazy-imported, and the day that import moves into a function the
  // backtest RPCs would fail in the bundle with no build error.
  '--hidden-import', 'capturetrail',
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
  '--hidden-import', 'script_examples',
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
  // AI agents over MCP. mcp_bridge is reached ONLY through the `--mcp-stdio`
  // early dispatch at the top of service.py — if it is missing, Claude
  // Desktop and Codex launch the exe and get an ImportError on stdout instead
  // of a protocol reply, which they report as "server failed to start".
  '--hidden-import', 'mcp_server',
  '--hidden-import', 'mcp_bridge',
  '--hidden-import', 'mcp_workbench',
  // The user's named agents. config.py imports it inside _validate_config, so
  // a bundle without it fails every config load — pinned rather than left to
  // static analysis finding a function-level import.
  '--hidden-import', 'mcp_agents',
  '--hidden-import', 'autopilot',
  // Connection health panel (healthCheck RPC).
  '--hidden-import', 'health',
  // First-run key check: maps a failed signed read to a fix (verifyCredentials).
  '--hidden-import', 'kalshi_key_check',
  '--hidden-import', 'forecast_ledger',
  '--hidden-import', 'paper_book',
  '--hidden-import', 'paper_exchange',
  '--hidden-import', 'shard_rail',
  // Log credential scrubbing. Same lazy-import reasoning as above, but the
  // failure mode is worse: every `import logscrub` in service.py sits in a
  // try/except that falls back to NO redaction, so a bundle missing this
  // module writes the Kalshi key, the RSA private key and both bot tokens
  // into backend.log silently — no error, no warning.
  '--hidden-import', 'logscrub',
  '--hidden-import', 'kalshi_perps_api',
  '--hidden-import', 'perps_ws',
  '--hidden-import', 'perps_farmer',
  // The WebSocket TLS fix. A frozen macOS Python has no usable OpenSSL
  // default verify paths, so ws_ssl.py builds the wss:// context from
  // certifi's CA bundle instead. certifi.where() points INSIDE the bundle,
  // so cacert.pem has to be collected as DATA — --collect-submodules only
  // brings the module. Without the .pem every market feed fails its
  // handshake while REST keeps working, which is what shipped in v5: the
  // mac app opened and never showed a price.
  // AI market analysis. Both SDKs are lazy-imported inside ai_analyst's
  // provider calls so the backend does not pay for them on every start, which
  // is exactly the pattern PyInstaller's static analysis can miss. Both are
  // pydantic-based and resolve model classes at import time, so EVERY
  // submodule is collected.
  //
  // --collect-submodules, not --collect-all: --collect-all also copied the
  // SDKs' .py SOURCES next to the PYZ that already holds them -- 1,379 files
  // for anthropic alone, relative paths up to 118 chars, which on a deep
  // custom install dir pushes past Windows' 260-char MAX_PATH. Neither SDK
  // reads a data file at runtime (no importlib.resources / metadata lookups;
  // what ships beside the code is .md, LICENSE and py.typed), and their one
  // binary dependency, jiter, is a static import PyInstaller follows.
  // `--selftest` below builds both real clients and sends a mocked request
  // through each, so a module this drops fails the build, not the user.
  '--hidden-import', 'ai_analyst',
  // OpenRouter, Gemini, Ollama and LM Studio. Plain httpx (already collected
  // below), no SDK. Imported at the top of ai_analyst today, pinned anyway:
  // without it every provider but two fails on the user's machine only.
  '--hidden-import', 'ai_providers',
  '--collect-submodules', 'anthropic',
  '--collect-submodules', 'openai',
  // The SDKs' HTTP stack. ai_providers.counted_client builds an
  // httpx2.Client itself (anthropic rejects a plain httpx one), and httpx2
  // imports httpcore2 and truststore INSIDE functions -- at client
  // construction -- so they are pinned rather than left to static analysis.
  // truststore's per-OS backends (_windows/_macos/_openssl) are submodules.
  '--collect-submodules', 'httpx2',
  '--collect-submodules', 'httpcore2',
  '--collect-submodules', 'truststore',
  '--hidden-import', 'ws_ssl',
  '--hidden-import', 'certifi',
  '--collect-data', 'certifi',
  // The perps farmer's Thursday maintenance window is Eastern time (it moves
  // with daylight saving). Windows has no IANA zone database, so zoneinfo
  // reads the tzdata PACKAGE's data files — collected as data, like certifi's
  // bundle. Missing, the farmer fails closed (stands down 06:50-10:10 UTC
  // every Thursday) and --selftest refuses the build.
  '--hidden-import', 'tzdata',
  '--collect-data', 'tzdata',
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
// Smoke-test the FROZEN bundle before electron-builder packages it. PyInstaller
// reports success for a bundle missing a runtime dependency: a hidden-import
// naming an uninstalled module is only a warning, and a data file nobody
// collected is not even that. Both then fail on the user's machine, where
// there is no system-Python fallback to catch them.
//
// This gate exists because v5 shipped a macOS build in exactly that state: no
// certifi CA bundle, so every wss:// feed failed its TLS handshake while REST
// kept working. The app opened, looked fine, and never showed a price. Nothing
// in the build said a word.
const exe = join(out, process.platform === 'win32'
  ? 'krypt-trader-backend.exe'
  : 'krypt-trader-backend');
console.log('>> Selftest: verifying the frozen bundle imports + has CA roots');
const st = spawnSync(exe, ['--selftest'], { stdio: 'inherit', windowsHide: true });
if (st.error) {
  console.error(`!! Could not run the frozen backend selftest: ${st.error.message}`);
  process.exit(1);
}
if (st.status !== 0) {
  console.error(
    '!! Frozen backend FAILED selftest (report above) -- refusing to ship it.\n' +
    '!! Check that the build venv has all of python/requirements.txt and that\n' +
    '!! scripts/build-python.mjs collects the failing module/data, then rebuild.\n' +
    '!! Aborting before electron-builder.',
  );
  process.exit(1);
}

console.log('>> OK — backend bundled + selftest PASSED at python/dist/krypt-trader-backend');
