// Loaded in <head> so the theme is set before first paint (no flash of the wrong theme).
// Order of precedence: the user's saved choice, else the operating system's preference.
(function () {
  var KEY = "optalerts-theme";
  var root = document.documentElement;
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;

  function saved() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }
  function system() { return media && media.matches ? "light" : "dark"; }

  function apply(theme) {
    root.setAttribute("data-theme", theme);
    var btn = document.getElementById("theme-toggle");
    if (btn) btn.textContent = theme === "dark" ? "☀ Light mode" : "☾ Dark mode"; // label = what a click switches to
    window.dispatchEvent(new Event("themechange")); // the canvas charts redraw on this
  }

  var current = saved() || system();
  root.setAttribute("data-theme", current);

  document.addEventListener("DOMContentLoaded", function () {
    var header = document.querySelector("header");
    if (!header) return;
    var btn = document.createElement("button");
    btn.id = "theme-toggle";
    btn.className = "theme-toggle";
    btn.type = "button";
    btn.title = "Switch between dark and light mode";
    btn.addEventListener("click", function () {
      current = current === "dark" ? "light" : "dark";
      try { localStorage.setItem(KEY, current); } catch (e) {}
      apply(current);
    });
    header.appendChild(btn);
    apply(current);
  });

  // Follow the OS setting live, but only while the user hasn't picked a theme themselves.
  if (media && media.addEventListener) {
    media.addEventListener("change", function () {
      if (!saved()) { current = system(); apply(current); }
    });
  }
})();
