import { filterAgentConfigPatch } from './system/sanitize';
import { app, BrowserWindow, Menu, Notification, screen, session, shell } from 'electron';
import { existsSync } from 'node:fs';
import { join } from 'node:path';
import {
  appendLog, broadcastState, noteAgentSeen, onStateBroadcast, openExternalGated, registerIpc,
} from './ipc';
import { setStartWithWindows } from './system/autostart';
import { startDiscordRpc, stopDiscordRpc } from './system/discord';
import { pythonBackend } from './system/python-backend';
import { runVersionMaintenance, sleepSync, takeOverOtherInstances } from './system/fresh-install';
import { getReferralUrl } from './system/referrals';
import * as store from './system/settings-store';
import { destroyTray, installTray, rebuild as rebuildTray } from './system/tray';
import { TRAY_HINT, trayTradingAction } from './system/tray-logic';

process.env.DIST_ELECTRON = __dirname;
process.env.DIST = join(__dirname, '..', 'dist');
process.env.VITE_PUBLIC = app.isPackaged
  ? process.env.DIST
  : join(__dirname, '..', 'public');

if (process.platform === 'win32') {
  app.setAppUserModelId('cc.krypt.trader');
}

let mainWindow: BrowserWindow | null = null;

function iconPath(): string {
  // Windows uses the multi-resolution .ico; Linux/macOS need a raster .png for
  // the window/taskbar icon, so list both and pick whichever exists.
  const file = process.platform === 'win32' ? 'krypt.ico' : 'krypt.png';
  const candidates = [
    app.isPackaged
      ? join(process.resourcesPath, 'app.asar.unpacked', 'resources', file)
      : join(process.cwd(), 'resources', file),
    app.isPackaged
      ? join(process.resourcesPath, file)
      : join(process.cwd(), 'resources', file),
    join(__dirname, '..', 'resources', file),
    join(__dirname, '..', 'resources', 'krypt.png'),
  ];
  for (const c of candidates) {
    if (existsSync(c)) return c;
  }
  return candidates[0];
}

function createMainWindow(): BrowserWindow {
  if (mainWindow && !mainWindow.isDestroyed()) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
    mainWindow.webContents.focus();
    return mainWindow;
  }
  const state = store.get();
  const bounds = state.windowBounds;
  const primary = screen.getPrimaryDisplay();
  const width = bounds?.width ?? Math.min(1380, primary.workArea.width - 40);
  const height = bounds?.height ?? Math.min(900, primary.workArea.height - 40);
  // Only reuse saved x/y if the window would still be visible on a connected
  // display — a monitor may have been unplugged / resolution changed since, which
  // would otherwise open the window off-screen and unreachable. Else let Electron
  // center it on the primary display.
  const onScreen = !!bounds && screen.getAllDisplays().some((d) => {
    const a = d.workArea;
    return (
      bounds.x < a.x + a.width && bounds.x + bounds.width > a.x &&
      bounds.y < a.y + a.height && bounds.y + bounds.height > a.y
    );
  });
  const x = onScreen ? bounds!.x : undefined;
  const y = onScreen ? bounds!.y : undefined;

  mainWindow = new BrowserWindow({
    width,
    height,
    minWidth: 1100,
    minHeight: 720,
    x,
    y,
    backgroundColor: '#0A0A0F',
    show: false,
    frame: false,
    titleBarStyle: 'hidden',
    icon: iconPath(),
    webPreferences: {
      preload: join(__dirname, 'preload.js'),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      // Kept OFF. With it on, Chromium throttles a hidden renderer's timers to
      // once a second and then, after five minutes, chained ones to once a
      // minute — and this app spends most of its life closed to the tray. The
      // renderer's state polls (6-12 s) and the toasts/notifications they
      // drive would go a minute stale. The backend RPC and its ping watchdog
      // live in main and don't care either way. What throttling WOULD have
      // stopped — the Agent Hub's WebGL loop and the aurora — is paused
      // explicitly instead, off the window:visibility events below.
      backgroundThrottling: false,
      // Hard-disable DevTools in shipped builds: openDevTools() and the default
      // Ctrl+Shift+I accelerator both become no-ops. Kept on in dev.
      devTools: !app.isPackaged,
    },
  });

  // Links in the window go the same way as the app's own buttons: through
  // the one gate in ipc.ts (shared/kalshiGate.ts says why).
  mainWindow.webContents.setWindowOpenHandler(({ url: target }) => {
    if (/^https?:\/\//i.test(target)) void openExternalGated(target);
    return { action: 'deny' };
  });
  mainWindow.webContents.on('will-navigate', (e, target) => {
    const dev = process.env['VITE_DEV_SERVER_URL'];
    if ((dev && target.startsWith(dev)) || target.startsWith('file://')) return;
    e.preventDefault();
    if (/^https?:\/\//i.test(target)) void openExternalGated(target);
  });

  const url = process.env['VITE_DEV_SERVER_URL'];
  if (url) {
    void mainWindow.loadURL(url);
  } else {
    void mainWindow.loadFile(join(process.env.DIST!, 'index.html'));
  }

  mainWindow.once('ready-to-show', () => {
    if (state.startMinimized && process.argv.includes('--autostart')) {
    } else {
      mainWindow?.show();
      mainWindow?.focus();
    }
  });

  const persistBounds = (): void => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (mainWindow.isMaximized() || mainWindow.isMinimized()) return;
    const b = mainWindow.getBounds();
    const cur = store.get();
    store.save({ ...cur, windowBounds: b });
  };
  mainWindow.on('move', persistBounds);
  mainWindow.on('resize', persistBounds);
  mainWindow.on('maximize', () => mainWindow?.webContents.send('window:maximizeChange', true));
  mainWindow.on('unmaximize', () => mainWindow?.webContents.send('window:maximizeChange', false));

  // Frameless windows on Windows often regain OS focus WITHOUT handing keyboard
  // focus to the web contents — so inputs show a caret but silently drop
  // keystrokes until you alt-tab away and back. Re-focusing the web contents on
  // every show/focus fixes the intermittent "can't type in a box" bug after a
  // tray-restore, minimize-restore, or alt-tab.
  const focusContents = (): void => {
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.focus();
  };
  mainWindow.on('show', focusContents);
  mainWindow.on('focus', focusContents);

  // Tell the renderer when nobody can see it. With backgroundThrottling off
  // (above) its visibilityState stays "visible" in the tray, so the Agent
  // Hub's 3D loop (a 2048² shadow map plus bloom, every frame) and the aurora
  // kept rendering at full rate behind a closed window. Blur is deliberately
  // not "hidden": a window on the second monitor is still being watched.
  const sendVisibility = (visible: boolean) => (): void => {
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send('window:visibility', visible);
  };
  mainWindow.on('minimize', sendVisibility(false));
  mainWindow.on('hide', sendVisibility(false));
  mainWindow.on('restore', sendVisibility(true));
  mainWindow.on('show', sendVisibility(true));

  mainWindow.on('close', (e) => {
    if (!quitting) {
      e.preventDefault();
      mainWindow?.hide();
      showTrayHintOnce();
    }
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });

  return mainWindow;
}

let quitting = false;

// Try to become the primary instance first. On the common path (fresh launch,
// nothing else running) the lock is free and we proceed WITHOUT paying the
// PowerShell process scan. Only when the lock is contended do we evict an
// OLDER-install instance holding it and retry — so a newly-opened version still
// takes over from an old one, but a normal launch and a same-install
// double-click-to-focus don't run the scan.
let gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  const evicted = takeOverOtherInstances();
  if (evicted > 0) {
    sleepSync(900); // let the killed instance release the lock
    gotLock = app.requestSingleInstanceLock();
  }
}
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    const w = createMainWindow();
    if (w.isMinimized()) w.restore();
    w.show();
    w.focus();
    w.webContents.focus();
  });

  app.whenReady().then(bootstrap);
}

function installCsp(): void {
  if (!app.isPackaged) return;
  session.defaultSession.webRequest.onHeadersReceived((details, cb) => {
    cb({
      responseHeaders: {
        ...details.responseHeaders,
        'Content-Security-Policy': [
          "default-src 'self'; script-src 'self'; " +
          "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; " +
          "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; " +
          "connect-src 'self'",
        ],
      },
    });
  });
}

async function bootstrap(): Promise<void> {
  // Drop the default application menu (and its Ctrl+Shift+I "Toggle Developer
  // Tools" accelerator) on Windows/Linux. NOT on macOS: nulling the menu there
  // also removes the Edit-role Cmd+C/V/X and Cmd+Q accelerators, breaking
  // clipboard + quit. DevTools is already hard-disabled in packaged builds via
  // webPreferences.devTools, so the leftover mac menu item is an inert no-op.
  if (process.platform !== 'darwin') {
    Menu.setApplicationMenu(null);
  }

  // On a version change, snapshot settings + DB for rollback and clear old
  // logs — user data is preserved across updates (the backend migrates the DB
  // schema itself). Runs BEFORE settings load / backend start so the snapshot
  // is taken from quiescent files.
  runVersionMaintenance();

  registerIpc();
  installCsp();

  // Lock this install to one randomly-picked referral link on first launch
  // (needs app ready for safeStorage). Later calls just read the choice back.
  getReferralUrl();

  const state = store.load();

  pythonBackend.onStatusChange((info) => {
    for (const w of BrowserWindow.getAllWindows()) {
      if (!w.isDestroyed()) {
        w.webContents.send('backend:info', info);
      }
    }
    rebuildTray(trayHandlers());
  });

  pythonBackend.onEvent((name, data) => {
    if (name === 'backend:ready') {
      const state = store.get();
      void pythonBackend
        .request('setConfig', { config: state.config })
        .catch(() => {
        });
    }
    if (name === 'script:configPatch') {
      // A supervisor script changed whitelisted config (engine switch /
      // strategy posture). Persist via the normal settings store so the UI,
      // settings.json, and the backend all agree. The backend already
      // whitelisted + rate-limited the patch; the store merge re-sanitizes
      // values.
      try {
        const patch = (data as { patch?: Record<string, unknown> })?.patch ?? {};
        if (Object.keys(patch).length > 0) {
          const next = store.patchConfig(patch as never);
          broadcastState(next);
          void pythonBackend
            .request('setConfig', { config: next.config })
            .catch(() => { /* retried on next config update */ });
        }
      } catch {
        /* best effort */
      }
    }
    if (name === 'mcp:configPatch') {
      // An AI agent changed engine settings it was permitted to (the backend
      // classified every key against the user's MCP permission toggles).
      // Persisted the same way as a supervisor script's patch. Main filters
      // again on its own: whatever the backend let through, an agent patch
      // must never carry the environment, credentials-adjacent keys, or the
      // agent's own permissions and caps.
      try {
        const patch = filterAgentConfigPatch(
          (data as { patch?: unknown })?.patch);
        if (Object.keys(patch).length > 0) {
          const next = store.patchConfig(patch as never);
          broadcastState(next);
          void pythonBackend
            .request('setConfig', { config: next.config })
            .catch(() => { /* retried on next config update */ });
        }
      } catch {
        /* best effort */
      }
    }
    if (name === 'remote:paired') {
      // The Telegram pairing handshake bound a chat id. Python only mutated
      // its in-memory copy and emitted this event — and nothing listened, so
      // the pairing was lost on the next restart AND wiped within a session by
      // any config push (the store re-sends remoteTelegramChatId: ''). The
      // user then had to re-pair after every start, while every pushed rule
      // alert was silently dropped. Main owns config, so it persists it here,
      // exactly as script:configPatch above does.
      try {
        const chatId = String((data as { chatId?: unknown })?.chatId ?? '').trim();
        if (chatId) {
          const next = store.patchConfig({ remoteTelegramChatId: chatId } as never);
          broadcastState(next);
          void pythonBackend
            .request('setConfig', { config: next.config })
            .catch(() => { /* retried on next config update */ });
        }
      } catch {
        /* best effort */
      }
    }
    for (const w of BrowserWindow.getAllWindows()) {
      if (w.isDestroyed()) continue;
      if (name === 'account:update') {
        w.webContents.send('data:account', data);
      } else if (name === 'position:new' || name === 'position:update') {
        w.webContents.send('data:position', data);
      } else if (name === 'signal:new') {
        w.webContents.send('data:signal', data);
      } else if (name === 'credentials:changed') {
        w.webContents.send('credentials:changed', data);
      } else if (name === 'data:reset') {
        w.webContents.send('data:reset', data);
      } else if (name === 'script:status') {
        w.webContents.send('scripts:status', data);
      } else if (name === 'script:log') {
        w.webContents.send('scripts:log', data);
      } else if (name === 'terminal:rule') {
        // A standing instruction the user wrote down has fired.
        w.webContents.send('terminal:rule', data);
      } else if (name === 'mcp:order') {
        // An AI agent placed an order (paper or live). Never silent.
        w.webContents.send('mcp:order', data);
      } else if (name === 'mcp:toolCall') {
        // One AI agent tool call (or a client connecting). Built backend-side
        // from whitelisted fields — no args, no token — and rate-limited
        // there, so this is a straight relay.
        noteAgentSeen(data as { client?: unknown; agentId?: unknown });
        w.webContents.send('mcp:toolCall', data);
      } else if (name === 'backend:authChanged' || name === 'backend:reconciled' || name === 'backend:ready' || name === 'backend:shutdown') {
      }
    }
  });

  pythonBackend.onLog((entry) => {
    appendLog(entry);
    for (const w of BrowserWindow.getAllWindows()) {
      if (!w.isDestroyed()) {
        w.webContents.send('logs:append', entry);
      }
    }
  });

  void pythonBackend.start().then(async () => {
    const start = Date.now();
    while (!pythonBackend.isRunning() && Date.now() - start < 8000) {
      await new Promise((r) => setTimeout(r, 200));
    }
    try {
      await pythonBackend.request('setConfig', { config: state.config });
    } catch {
    }
  });

  void startDiscordRpc();

  installTray(trayHandlers());
  onStateBroadcast(() => rebuildTray(trayHandlers()));

  if (app.isPackaged) {
    setStartWithWindows(state.startWithWindows);
  }

  const launchedAtLogin =
    (() => {
      try {
        return app.getLoginItemSettings().wasOpenedAtLogin === true;
      } catch {
        return false;
      }
    })() ||
    process.argv.some((a) => a === '--autostart' || a === '--hidden');

  if (!(state.startMinimized && launchedAtLogin)) {
    createMainWindow();
  }
}

function trayHandlers() {
  return {
    openWindow: () => { createMainWindow(); },
    toggleTrading: toggleTradingFromTray,
    isTrading: () => store.get().config.enableTrading,
    isLive: () => store.get().config.accountMode === 'live',
    quit: () => {
      quitting = true;
      app.quit();
    },
  };
}

/**
 * The first time the window's X hides the app, say so. A window that closes
 * and an app that keeps trading in the tray look identical from the outside,
 * and "I closed it" was the most natural thing for a new user to believe
 * while the bot (or their agents) kept placing orders. Once only: after that
 * the tray tooltip and the title bar's "Close to tray" label carry it.
 */
function showTrayHintOnce(): void {
  try {
    const cur = store.get();
    if (cur.trayHintShown) return;
    store.save({ ...cur, trayHintShown: true });
    if (Notification.isSupported()) {
      new Notification({ title: TRAY_HINT.title, body: TRAY_HINT.body }).show();
    }
  } catch { /* a notice must never stop the window hiding */ }
}

async function toggleTradingFromTray(): Promise<void> {
  const cur = store.get();
  // Resuming LIVE from the tray would arm real-money orders with none of the
  // top bar's confirmation: open the app on the Dashboard instead, where the
  // Start button asks first.
  if (trayTradingAction(cur.config.enableTrading, cur.config.accountMode === 'live') === 'open') {
    const w = createMainWindow();
    const go = (): void => { if (!w.isDestroyed()) w.webContents.send('app:navigate', 'dashboard'); };
    if (w.webContents.isLoading()) w.webContents.once('did-finish-load', go);
    else go();
    return;
  }
  const next = store.patchConfig({ enableTrading: !cur.config.enableTrading });
  broadcastState(next);
  if (pythonBackend.isRunning()) {
    try {
      await pythonBackend.request('setConfig', { config: next.config });
    } catch {
      // The tray has no toast surface — without this the engine can keep
      // trading (or stay stopped) while the tray checkmark says otherwise.
      const msg =
        'Trading toggle saved, but the backend did not confirm it — the engine may still be '
        + (cur.config.enableTrading ? 'running' : 'stopped')
        + '. Check Settings, Privacy & logs.';
      appendLog({
        ts: new Date().toISOString(), level: 'WARN', source: 'main',
        msg: `tray toggle: ${msg}`,
      });
      if (Notification.isSupported()) {
        new Notification({ title: 'Krypt Trader', body: msg }).show();
      }
    }
  }
  rebuildTray(trayHandlers());
}

// macOS: closing the window destroys it, and without this the Dock icon
// becomes inert — there is no way back into the app. The tray menu is not a
// substitute; it lives in the menu bar and users close to the Dock.
app.on('activate', () => {
  createMainWindow();
});

app.on('window-all-closed', (e: Electron.Event) => {
  e.preventDefault();
});

app.on('before-quit', async () => {
  quitting = true;
  stopDiscordRpc();
  destroyTray();
  await pythonBackend.stop();
});
