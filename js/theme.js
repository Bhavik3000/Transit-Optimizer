// Appearance: dark by default, light or "match my device" on request.
// The first paint is themed by a tiny inline script in index.html; this module
// wires the picker in Settings and the pointer light on cards.

const KEY = "theme";

export function themeChoice() {
  return localStorage.getItem(KEY) || "dark";
}

export function resolvedTheme(choice = themeChoice()) {
  if (choice === "auto") return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  return choice === "light" ? "light" : "dark";
}

export const isDark = () => (document.documentElement.dataset.theme || resolvedTheme()) !== "light";

function apply(choice) {
  const theme = resolvedTheme(choice);
  document.documentElement.dataset.theme = theme;
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", theme === "light" ? "#f4f6fa" : "#07090e");
  window.dispatchEvent(new CustomEvent("themechange", { detail: theme }));
}

function wirePicker() {
  const radios = document.querySelectorAll('input[name="theme"]');
  radios.forEach((r) => {
    r.checked = r.value === themeChoice();
    r.addEventListener("change", () => {
      if (!r.checked) return;
      localStorage.setItem(KEY, r.value);
      apply(r.value);
    });
  });
  matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => {
    if (themeChoice() === "auto") apply("auto");
  });
}

// A soft light that follows the pointer across cards (mouse and pen only).
function wireSpotlight() {
  if (!matchMedia("(hover: hover) and (pointer: fine)").matches) return;
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  let last = null;
  document.addEventListener("pointermove", (e) => {
    const card = e.target.closest?.(".card, .value-grid li");
    if (last && last !== card) last.classList.remove("spot");
    last = card;
    if (!card) return;
    const r = card.getBoundingClientRect();
    card.style.setProperty("--mx", `${e.clientX - r.left}px`);
    card.style.setProperty("--my", `${e.clientY - r.top}px`);
    card.classList.add("spot");
  }, { passive: true });
}

apply(themeChoice());
wirePicker();
wireSpotlight();
