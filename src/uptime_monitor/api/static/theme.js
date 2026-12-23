"use strict";

// Runs before first paint (loaded without `defer`) so the page never flashes the wrong theme.
// Saved choice wins; otherwise follow the operating system preference.
(() => {
  let theme = null;
  try {
    theme = localStorage.getItem("uptime-theme");
  } catch {
    // Storage unavailable (privacy mode): fall back to the system preference.
  }
  if (theme !== "light" && theme !== "dark") {
    theme = matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }
  document.documentElement.dataset.theme = theme;
})();
