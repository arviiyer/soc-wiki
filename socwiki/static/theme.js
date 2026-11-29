// Loaded in <head> so the saved theme applies before first paint (no flash).
(function () {
  try {
    var theme = localStorage.getItem("socwiki:theme");
    if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
  } catch (e) { /* storage unavailable: follow the OS setting */ }
})();
