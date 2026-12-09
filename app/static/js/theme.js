(() => {
  const STORAGE_KEY = "mv_theme";

  const resolveInitialTheme = () => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved === "dark" || saved === "light") return saved;
    } catch {
      // Ignore storage access errors
    }
    return "light";
  };

  const applyTheme = (theme) => {
    const normalized = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-bs-theme", normalized);
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      const icon = btn.querySelector("[data-theme-icon]");
      const label = btn.querySelector("[data-theme-label]");
      btn.setAttribute(
        "aria-label",
        normalized === "dark" ? "Switch to Bright Mode" : "Switch to Dark Mode"
      );
      btn.setAttribute("aria-pressed", normalized === "dark" ? "true" : "false");
      if (icon) {
        icon.className = normalized === "dark" ? "bi bi-sun-fill text-warning" : "bi bi-moon-stars-fill";
      }
      if (label) {
        label.textContent = normalized === "dark" ? "Bright Mode" : "Dark Mode";
      }
    });
  };

  // Run immediately in <head> before paint to prevent FOUC
  applyTheme(resolveInitialTheme());

  document.addEventListener("DOMContentLoaded", () => {
    applyTheme(document.documentElement.getAttribute("data-bs-theme") || resolveInitialTheme());
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const current = document.documentElement.getAttribute("data-bs-theme") === "dark" ? "dark" : "light";
        const next = current === "dark" ? "light" : "dark";
        try {
          localStorage.setItem(STORAGE_KEY, next);
        } catch {
          // Ignore storage access errors
        }
        applyTheme(next);
      });
    });
  });
})();
