import * as THREE from 'three';

// First-person "walk it as a human" mode, shared by the Spaceship and the
// Council. The scenes stay exactly as they are — same crew, same live data,
// same HUD — only the camera changes hands: WASD / arrows to walk, the mouse
// to look (pointer lock, so a long recording never hits the window edge),
// Shift to run. It is a camera, nothing more: the hub's read-only contract
// (invariant 10) does not change because someone is standing in it.
//
// Collision is deliberately simple and pure (`collide`), so it can be tested
// without a GPU: walls are thick segments, props are circles, and the walker
// is a circle pushed out of both. Sliding along a wall falls out of pushing
// out along the contact normal.

export type Seg = readonly [x0: number, z0: number, x1: number, z1: number];
export type Circle = readonly [x: number, z: number, r: number];

export interface WalkSpace {
  /** Wall centre-lines; a wall is `wallT` thick. */
  walls: Seg[];
  /** Solid props on the floor. */
  props: Circle[];
  wallT: number;
  /** Where a walk starts and which way it faces (yaw 0 looks down -z). */
  start: { x: number; z: number; yaw: number; pitch?: number };
  /** Eye height above the floor, world units (~metres). */
  eye: number;
  /** Walking speed, units per second (Shift doubles it). */
  speed: number;
  /** Doors out: the stretch of a wall line a door spans. Walking into one —
   *  pressed against any part of it, not near it — ends the walk and hands
   *  the camera back to the overview. (A point with a reach was tried first:
   *  a 3.5 m vault door only answered at its centre.) */
  exits?: Seg[];
}

function segDist(x: number, z: number, [ax, az, bx, bz]: Seg): number {
  const dx = bx - ax, dz = bz - az;
  const len2 = dx * dx + dz * dz || 1e-9;
  const t = Math.max(0, Math.min(1, ((x - ax) * dx + (z - az) * dz) / len2));
  return Math.hypot(x - (ax + dx * t), z - (az + dz * t));
}

/** How far (x, z) is from the nearest door out, or Infinity. */
export function exitDistance(x: number, z: number, space: Pick<WalkSpace, 'exits'>): number {
  let best = Infinity;
  for (const s of space.exits ?? []) best = Math.min(best, segDist(x, z, s));
  return best;
}

/** Pressed against a door out: as close as the wall lets a body get. */
export function atExit(x: number, z: number, space: Pick<WalkSpace, 'exits' | 'wallT'>): boolean {
  return exitDistance(x, z, space) <= BODY_R + space.wallT / 2 + 0.06;
}

/** The walker's radius: shoulder room, so the lens never clips a wall. */
export const BODY_R = 0.28;

/**
 * Push a circle at (x, z) out of every wall and prop it overlaps. Two passes,
 * because leaving one wall at a corner can put you into its neighbour.
 */
export function collide(x: number, z: number, space: Pick<WalkSpace, 'walls' | 'props' | 'wallT'>, r = BODY_R): [number, number] {
  for (let pass = 0; pass < 3; pass++) {
    let moved = false;
    for (const [ax, az, bx, bz] of space.walls) {
      const dx = bx - ax, dz = bz - az;
      const len2 = dx * dx + dz * dz || 1e-9;
      const t = Math.max(0, Math.min(1, ((x - ax) * dx + (z - az) * dz) / len2));
      const px = ax + dx * t, pz = az + dz * t;
      const ox = x - px, oz = z - pz;
      const d = Math.hypot(ox, oz);
      const min = r + space.wallT / 2;
      if (d < min) {
        // Exactly on the line: push off it along its normal.
        const [nx, nz] = d > 1e-6 ? [ox / d, oz / d] : [-dz / Math.sqrt(len2), dx / Math.sqrt(len2)];
        x = px + nx * min;
        z = pz + nz * min;
        moved = true;
      }
    }
    for (const [cx, cz, cr] of space.props) {
      const ox = x - cx, oz = z - cz;
      const d = Math.hypot(ox, oz);
      const min = r + cr;
      if (d < min) {
        const [nx, nz] = d > 1e-6 ? [ox / d, oz / d] : [1, 0];
        x = cx + nx * min;
        z = cz + nz * min;
        moved = true;
      }
    }
    if (!moved) break;
  }
  return [x, z];
}

/**
 * Move from (x, z) by (dx, dz) without passing THROUGH a wall: a fast step
 * is split so no sub-step is longer than the body is wide.
 */
export function step(x: number, z: number, dx: number, dz: number, space: Pick<WalkSpace, 'walls' | 'props' | 'wallT'>): [number, number] {
  const dist = Math.hypot(dx, dz);
  const n = Math.max(1, Math.ceil(dist / (BODY_R * 0.5)));
  for (let i = 0; i < n; i++) [x, z] = collide(x + dx / n, z + dz / n, space);
  return [x, z];
}

type Key = 'f' | 'b' | 'l' | 'r' | 'tl' | 'tr';
const MOVE_KEYS: Record<string, Key> = {
  KeyW: 'f', ArrowUp: 'f', KeyS: 'b', ArrowDown: 'b',
  KeyA: 'l', KeyD: 'r',
  // ← / → turn: a keyboard pan is perfectly steady, which a hand on a mouse
  // isn't — the one to use for a slow, recorded look round a room. (E is the
  // scene's: talk.)
  ArrowLeft: 'tl', ArrowRight: 'tr',
};
const TURN_RATE = 1.1; // rad/s

/** The first-person rig: input, movement, head bob, and the camera pose. */
export class Walker {
  x = 0;
  z = 0;
  yaw = 0;
  pitch = 0;
  /** Pointer lock is held (mouse look is live). */
  locked = false;
  /** Vertical field of view, degrees; the wheel zooms it (a tighter lens
   *  for a close-up, a wider one for a room). */
  fov = 68;
  /** Set when this step walked through an exit; the engine ends the walk
   *  (outside its own update, so no camera swap happens mid-frame). */
  exited = false;
  /** In a conversation: you stand still and the mouse is free to click. */
  frozen = false;
  /** The scene's own keys (E to talk, 1–9 to answer): return true to take
   *  the key — it then never moves the walker. */
  onKey: ((code: string) => boolean) | null = null;
  /** A click while frozen (on the dialogue), in client coordinates. */
  onClick: ((clientX: number, clientY: number) => void) | null = null;
  private vx = 0;
  private vz = 0;
  private bob = 0;
  private keys = new Set<Key>();
  private run = false;
  private dragLook: { x: number; y: number; yaw: number; pitch: number } | null = null;

  constructor(public space: WalkSpace) {
    this.reset();
  }

  reset(): void {
    const s = this.space.start;
    [this.x, this.z] = collide(s.x, s.z, this.space);
    this.yaw = s.yaw;
    this.pitch = s.pitch ?? 0;
    this.vx = this.vz = 0;
    this.fov = 68;
    this.exited = false;
    this.keys.clear();
  }

  /** Distance to the nearest door out, for a door that opens as you come. */
  get exitDist(): number {
    return exitDistance(this.x, this.z, this.space);
  }

  /** Listen on the canvas (look) and the window (keys). Returns detach. */
  attach(el: HTMLCanvasElement): () => void {
    const onKey = (down: boolean) => (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if (e.key === 'Shift') this.run = down;
      if (down && this.onKey?.(e.code)) { e.preventDefault(); return; }
      // Space would scroll the page out from under the shot.
      if (e.code === 'Space') { e.preventDefault(); return; }
      const k = MOVE_KEYS[e.code];
      if (!k) return;
      e.preventDefault();
      if (down) this.keys.add(k);
      else this.keys.delete(k);
    };
    const kd = onKey(true), ku = onKey(false);
    // Losing focus mid-step must not leave you walking into a wall forever.
    const blur = () => { this.keys.clear(); this.run = false; };
    const look = (mx: number, my: number) => {
      if (this.frozen) return;
      this.yaw -= mx * 0.0022;
      this.pitch = THREE.MathUtils.clamp(this.pitch - my * 0.0022, -1.2, 1.2);
    };
    const move = (e: PointerEvent) => {
      if (document.pointerLockElement === el) { look(e.movementX, e.movementY); return; }
      const d = this.dragLook;
      if (!d || this.frozen) return;
      // Fallback when pointer lock is refused: drag to look.
      this.yaw = d.yaw - (e.clientX - d.x) * 0.0035;
      this.pitch = THREE.MathUtils.clamp(d.pitch - (e.clientY - d.y) * 0.0035, -1.2, 1.2);
    };
    const down = (e: PointerEvent) => {
      if (e.button !== 0 || document.pointerLockElement === el) return;
      if (this.frozen) { this.onClick?.(e.clientX, e.clientY); return; }
      this.dragLook = { x: e.clientX, y: e.clientY, yaw: this.yaw, pitch: this.pitch };
      try {
        const p = el.requestPointerLock() as unknown;
        if (p instanceof Promise) p.catch(() => { /* drag-look still works */ });
      } catch { /* drag-look still works */ }
    };
    const up = () => { this.dragLook = null; };
    // The scene's own wheel handler (zoom) is detached while walking; without
    // this one the wheel scrolled the page under the canvas.
    const wheel = (e: WheelEvent) => {
      e.preventDefault();
      this.fov = THREE.MathUtils.clamp(this.fov * Math.exp(e.deltaY * 0.001), 35, 85);
    };
    const lockChange = () => { this.locked = document.pointerLockElement === el; };
    el.addEventListener('pointerdown', down);
    el.addEventListener('pointermove', move);
    el.addEventListener('wheel', wheel, { passive: false });
    window.addEventListener('pointerup', up);
    window.addEventListener('keydown', kd);
    window.addEventListener('keyup', ku);
    window.addEventListener('blur', blur);
    document.addEventListener('pointerlockchange', lockChange);
    return () => {
      el.removeEventListener('pointerdown', down);
      el.removeEventListener('pointermove', move);
      el.removeEventListener('wheel', wheel);
      window.removeEventListener('pointerup', up);
      window.removeEventListener('keydown', kd);
      window.removeEventListener('keyup', ku);
      window.removeEventListener('blur', blur);
      document.removeEventListener('pointerlockchange', lockChange);
      if (document.pointerLockElement === el) document.exitPointerLock();
      this.locked = false;
      blur();
    };
  }

  update(dt: number): void {
    if (this.frozen) {
      this.vx = this.vz = 0;
      return;
    }
    this.yaw += ((this.keys.has('tl') ? 1 : 0) - (this.keys.has('tr') ? 1 : 0)) * TURN_RATE * dt;
    const fwd = (this.keys.has('f') ? 1 : 0) - (this.keys.has('b') ? 1 : 0);
    const side = (this.keys.has('r') ? 1 : 0) - (this.keys.has('l') ? 1 : 0);
    // yaw 0 looks down -z; "right" is +x at yaw 0
    const sy = Math.sin(this.yaw), cy = Math.cos(this.yaw);
    let wx = -sy * fwd + cy * side;
    let wz = -cy * fwd - sy * side;
    const len = Math.hypot(wx, wz);
    if (len > 0) { wx /= len; wz /= len; }
    const speed = this.space.speed * (this.run ? 2 : 1);
    // Ease in and out: a camera that starts and stops dead reads as a game
    // engine debug view, not as someone walking.
    const k = 1 - Math.exp(-10 * dt);
    this.vx += (wx * speed - this.vx) * k;
    this.vz += (wz * speed - this.vz) * k;
    [this.x, this.z] = step(this.x, this.z, this.vx * dt, this.vz * dt, this.space);
    // Only a step that MOVED counts: standing still by a door (or spawning
    // near one) never throws you out.
    if (len > 0 && atExit(this.x, this.z, this.space)) this.exited = true;
    const v = Math.hypot(this.vx, this.vz);
    this.bob += dt * v * 2.1;
  }

  /** Pose a perspective camera at the walker's eye. */
  apply(cam: THREE.PerspectiveCamera): void {
    const v = Math.min(1, Math.hypot(this.vx, this.vz) / this.space.speed);
    const bobY = Math.sin(this.bob * 2) * 0.035 * v;
    const bobX = Math.cos(this.bob) * 0.02 * v;
    cam.position.set(this.x + Math.cos(this.yaw) * bobX, this.space.eye + bobY, this.z - Math.sin(this.yaw) * bobX);
    cam.rotation.set(this.pitch, this.yaw, 0, 'YXZ');
    cam.updateMatrixWorld();
  }
}

/** A label at `p` is worth drawing in first person: in front of the lens and
 *  near enough to read. Projected NDC z > 1 is behind the camera — drawn
 *  anyway it lands mirrored on screen, which in a walk is everywhere. */
export function visibleFrom(cam: THREE.Camera, p: THREE.Vector3, maxDist: number): boolean {
  const toP = p.clone().sub(cam.position);
  if (toP.lengthSq() > maxDist * maxDist) return false;
  const fwd = new THREE.Vector3(0, 0, -1).applyQuaternion(cam.quaternion);
  return toP.dot(fwd) > 0.3;
}
