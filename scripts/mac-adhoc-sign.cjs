// electron-builder `afterPack` hook — macOS only.
//
// Why this exists: "Krypt Trader is damaged and can't be opened."
//
// electron-builder rewrites the packaged bundle after Electron ships it —
// renames Contents/MacOS/Electron, rewrites Info.plist, injects app.asar and
// the PyInstaller backend into Contents/Resources. Every one of those edits
// invalidates the signature Electron came with. CI builds with
// CSC_IDENTITY_AUTO_DISCOVERY=false (no Apple cert), so electron-builder then
// skips its own signing step and ships a bundle whose seal is *broken* rather
// than merely absent.
//
// On Apple Silicon that is fatal: the kernel refuses to exec a Mach-O whose
// signature doesn't verify, and Gatekeeper reports it as "damaged". That is
// why `xattr -dr com.apple.quarantine` does not help — quarantine was never
// the problem. (It also explains the one workaround that did work: opening
// Contents/MacOS/Krypt Trader directly only validates that single Mach-O,
// never the bundle seal.)
//
// Fix: give the finished bundle a valid ad-hoc signature. Nested Mach-O files
// under Contents/Resources/python (the PyInstaller backend and its dylibs)
// are signed first — `codesign --deep` treats anything in Resources/ as data,
// not code, so it would leave them unsigned and the app unlaunchable.
//
// This is NOT a substitute for a real Developer ID + notarization: an ad-hoc
// signed app still needs the user to allow it once in System Settings >
// Privacy & Security. It is the difference between "can be opened with one
// click" and "cannot be opened at all".

const { execFileSync, spawnSync } = require('node:child_process');
const { readdirSync, statSync } = require('node:fs');
const { join } = require('node:path');

const CODESIGN_ARGS = ['--force', '--sign', '-', '--timestamp=none'];

function isMachO(file) {
  const out = spawnSync('file', ['--brief', file], { encoding: 'utf8' });
  return out.status === 0 && /Mach-O/.test(out.stdout || '');
}

function* walk(dir) {
  let entries;
  try {
    entries = readdirSync(dir, { withFileTypes: true });
  } catch {
    return;
  }
  for (const e of entries) {
    const p = join(dir, e.name);
    // Don't follow symlinks — PyInstaller and the Python framework are full of
    // them, and signing through one signs the same file repeatedly.
    if (e.isSymbolicLink()) continue;
    if (e.isDirectory()) yield* walk(p);
    else if (e.isFile()) yield p;
  }
}

// Deliberately probes the keychain rather than trusting
// CSC_IDENTITY_AUTO_DISCOVERY: the env var is unset for a plain
// `npm run dist` on a developer's Mac, and treating "discovery is on" as
// "a certificate exists" is exactly how the broken-signature build got out.
function hasRealIdentity(context) {
  if (process.env.CSC_LINK || process.env.CSC_NAME) return true;
  if (typeof context.packager.platformSpecificBuildOptions.identity === 'string') return true;
  if (process.env.CSC_IDENTITY_AUTO_DISCOVERY === 'false') return false;
  const found = spawnSync('security', ['find-identity', '-v', '-p', 'codesigning'], {
    encoding: 'utf8',
  });
  return found.status === 0 && /Developer ID Application/.test(found.stdout || '');
}

exports.default = async function macAdhocSign(context) {
  if (context.electronPlatformName !== 'darwin') return;

  // A real Developer ID build signs (and notarizes) properly on its own.
  // Leave it alone: an ad-hoc signature over a Developer ID one strips the
  // notarization, and ad-hoc nested binaries fail notarization outright.
  if (hasRealIdentity(context)) {
    console.log('>> mac-adhoc-sign: real signing identity available, skipping ad-hoc pass');
    return;
  }

  const appName = `${context.packager.appInfo.productFilename}.app`;
  const appPath = join(context.appOutDir, appName);
  statSync(appPath);

  const nested = [...walk(join(appPath, 'Contents', 'Resources', 'python'))].filter(isMachO);
  console.log(`>> mac-adhoc-sign: ${nested.length} nested Mach-O file(s) in Resources/python`);
  for (const f of nested) {
    execFileSync('codesign', [...CODESIGN_ARGS, f], { stdio: 'inherit' });
  }

  // --deep handles the Electron framework, the three Helper apps and the
  // main executable, inside-out, in that order.
  execFileSync('codesign', [...CODESIGN_ARGS, '--deep', appPath], { stdio: 'inherit' });

  // A signature that doesn't verify is worse than none — fail the build here
  // rather than ship another "damaged" DMG.
  execFileSync('codesign', ['--verify', '--strict', '--verbose=2', appPath], { stdio: 'inherit' });
  console.log(`>> mac-adhoc-sign: OK — ${appName} carries a valid ad-hoc signature`);
};
