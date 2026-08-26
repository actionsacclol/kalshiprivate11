import { join } from 'node:path';
import { ensureVenv, run, VENV_PY } from './python-utils.mjs';

// Point the backend at the installed app's data dir so it backfills the same
// DB the app records into (unless the user already set KRYPT_TRADER_USERDATA).
if (!process.env.KRYPT_TRADER_USERDATA && process.env.APPDATA) {
  process.env.KRYPT_TRADER_USERDATA = join(process.env.APPDATA, 'Krypt Trader');
}

ensureVenv();
run(VENV_PY, ['crypto15m_backfill.py', ...process.argv.slice(2)]);
