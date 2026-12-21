// Small motion helpers. Every effect is skipped when the user prefers reduced motion.

const reduced = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

/** Replace an element's text with a rolling transition when the value changes. */
export function roll(node, value, unit) {
  const key = `${value}|${unit || ""}`;
  if (node.dataset.value === key) return;
  const changed = node.dataset.value !== undefined;
  node.dataset.value = key;
  const num = document.createElement("span");
  num.className = changed && !reduced() ? "num roll" : "num";
  num.textContent = value;
  node.replaceChildren(num);
  if (unit) {
    const u = document.createElement("span");
    u.className = "unit";
    u.textContent = unit;
    node.append(u);
  }
}

export function buzz(pattern = [60, 40, 60]) {
  if (!reduced()) navigator.vibrate?.(pattern);
}

/** A short burst of confetti for milestones. Pure CSS transforms, removed after. */
export function confetti(count = 70) {
  if (reduced()) return;
  const box = document.getElementById("confetti");
  const colors = ["var(--ok)", "var(--accent)", "var(--tight)", "#ff7ab6", "#a78bfa"];
  for (let i = 0; i < count; i++) {
    const p = document.createElement("i");
    const x = (Math.random() - 0.5) * 120;
    p.style.cssText = `left:${50 + (Math.random() - 0.5) * 30}vw;background:${colors[i % colors.length]};` +
      `--x:${x}vw;--r:${Math.random() * 720 - 360}deg;--d:${0.9 + Math.random() * 1.1}s;` +
      `width:${6 + Math.random() * 6}px;height:${8 + Math.random() * 8}px;animation-delay:${Math.random() * 0.15}s`;
    box.append(p);
    setTimeout(() => p.remove(), 2600);
  }
}
