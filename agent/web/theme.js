"use strict";
// Light or dark: this browser's choice (Settings, Appearance), else the device's. Runs before the
// page paints, so it never flashes the wrong colours. The choice stays in this browser only.
(() => {
  const KEY = "veyra-theme";
  const query = window.matchMedia("(prefers-color-scheme: dark)");
  const chosen = () => { try { return localStorage.getItem(KEY) || "system"; } catch { return "system"; } };
  function apply() {
    const choice = chosen();
    const theme = choice === "light" || choice === "dark" ? choice : query.matches ? "dark" : "light";
    document.documentElement.dataset.theme = theme;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === "dark" ? "#0f2420" : "#e9efeb";
  }
  query.addEventListener("change", apply);
  window.VeyraTheme = {
    get: chosen,
    set(choice) {
      try { if (choice === "system") localStorage.removeItem(KEY); else localStorage.setItem(KEY, choice); } catch {}
      apply();
    },
  };
  apply();
  document.addEventListener("DOMContentLoaded", apply);
})();
