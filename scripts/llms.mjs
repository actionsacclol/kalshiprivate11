// Rewrites llms.txt from the code (python/llms_txt.py).
import { ensureVenv, run, VENV_PY } from './python-utils.mjs';

ensureVenv();
run(VENV_PY, ['llms_txt.py', '--write']);
