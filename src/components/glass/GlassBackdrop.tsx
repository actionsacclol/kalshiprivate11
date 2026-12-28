/**
 * What sits behind the whole app: near-black, a faint grid and film grain. Glass
 * only reads as glass when there is something behind it to bend, and a straight
 * line shows that better than a glow does. All of it is static, so it costs
 * nothing after the first frame.
 */
export function GlassBackdrop() {
  return (
    <div aria-hidden className="glass-backdrop">
      <div className="glass-grid" />
      <div className="glass-grain" />
      <div className="glass-vignette" />
    </div>
  );
}
