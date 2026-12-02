import { app, Menu, Tray, nativeImage } from 'electron';
import { join } from 'node:path';
import { existsSync } from 'node:fs';
import { trayTradingLabel } from './tray-logic';

let tray: Tray | null = null;

interface TrayHandlers {
  openWindow: () => void;
  toggleTrading: () => void;
  isTrading: () => boolean;
  /** Live (real money) rather than Paper: changes what Resume does. */
  isLive: () => boolean;
  quit: () => void;
}

// Windows is the only platform whose nativeImage can decode .ico. macOS and
// Linux silently return an EMPTY image for one — which on macOS produced a
// zero-width, invisible, unclickable menu-bar item, i.e. no tray at all.
function iconPath(): string {
  const file = process.platform === 'win32' ? 'krypt.ico' : 'krypt.png';
  const candidates = [
    app.isPackaged
      ? join(process.resourcesPath, 'app.asar.unpacked', 'resources', file)
      : join(process.cwd(), 'resources', file),
    app.isPackaged ? join(process.resourcesPath, file) : join(process.cwd(), 'resources', file),
    join(__dirname, '..', 'resources', file),
    join(__dirname, '..', 'resources', 'krypt.png'),
    join(process.cwd(), 'resources', 'krypt.png'),
  ];
  for (const c of candidates) {
    if (existsSync(c)) return c;
  }
  return candidates[candidates.length - 1];
}

// krypt.png is 632x612. Handed to Tray unscaled, macOS stretches the menu bar
// to fit it; Linux panels do much the same. Both want roughly a 16-22pt glyph.
function trayImage(): Electron.NativeImage {
  const img = nativeImage.createFromPath(iconPath());
  if (img.isEmpty()) return img;
  if (process.platform === 'win32') return img;
  const size = process.platform === 'darwin' ? 18 : 22;
  const scaled = img.resize({ width: size, height: size, quality: 'best' });
  // A template image is drawn as a mask, so the icon tracks the menu bar
  // through light/dark mode and Reduce Transparency instead of staying a
  // fixed-colour square that disappears against one of them.
  if (process.platform === 'darwin') scaled.setTemplateImage(true);
  return scaled;
}

export function installTray(handlers: TrayHandlers): Tray {
  if (tray && !tray.isDestroyed()) return tray;
  const img = trayImage();
  tray = new Tray(img.isEmpty() ? nativeImage.createEmpty() : img);
  // An empty image is an invisible tray item on macOS. Fall back to a text
  // title so the menu — which owns Pause Trading and Quit — stays reachable.
  if (img.isEmpty() && process.platform === 'darwin') tray.setTitle('KT');
  tray.setToolTip('Krypt Trader — still running. Right-click → Quit to stop it.');
  tray.on('click', () => handlers.openWindow());
  tray.on('double-click', () => handlers.openWindow());
  rebuild(handlers);
  return tray;
}

export function rebuild(handlers: TrayHandlers): void {
  if (!tray) return;
  const trading = handlers.isTrading();
  const menu = Menu.buildFromTemplate([
    { label: 'Open Krypt Trader', click: () => handlers.openWindow() },
    { type: 'separator' },
    {
      // In Live, Resume opens the app instead of arming the bot (see
      // tray-logic.ts): the real-money confirm lives on the Start button.
      label: trayTradingLabel(trading, handlers.isLive()),
      click: () => handlers.toggleTrading(),
    },
    { type: 'separator' },
    { label: 'Quit Krypt Trader', click: () => handlers.quit() },
  ]);
  tray.setContextMenu(menu);
}

export function destroyTray(): void {
  if (tray && !tray.isDestroyed()) tray.destroy();
  tray = null;
}
