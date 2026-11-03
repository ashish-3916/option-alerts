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
    // desktop-notification switch: the engine reads the saved setting on every alert, so it applies at once
    var nb = document.createElement("button");
    nb.id = "notif-toggle"; nb.className = "theme-toggle notif-toggle"; nb.type = "button";
    // which strategies notify: a small panel of checkboxes, one per strategy and candle size
    var fb = document.createElement("button");
    fb.id = "notif-filter"; fb.className = "theme-toggle notif-filter"; fb.type = "button"; fb.textContent = "Filter ▾"; fb.hidden = true;
    var panel = document.createElement("div");
    panel.className = "notif-panel"; panel.hidden = true;
    var chosen = [], lanes = [];
    function post(body) {
      return fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
        .then(function (r) { return r.json(); });
    }
    function drawFilter() {
      fb.textContent = "Filter: " + (chosen.length === lanes.length ? "all" : chosen.length === 0 ? "none" : chosen.length + " of " + lanes.length) + " ▾";
      panel.textContent = "";
      var t = document.createElement("div"); t.className = "np-title"; t.textContent = "Notify me for";
      panel.appendChild(t);
      lanes.forEach(function (l) {
        var row = document.createElement("label"); row.className = "np-row";
        var cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = chosen.indexOf(l.key) >= 0;
        cb.addEventListener("change", function () {
          var next = chosen.filter(function (k) { return k !== l.key; });
          if (cb.checked) next.push(l.key);
          post({ notify_lanes: next }).then(function (d) { chosen = d.notify_lanes; drawFilter(); }).catch(function () {});
        });
        row.appendChild(cb); row.appendChild(document.createTextNode(" " + l.label));
        panel.appendChild(row);
      });
      var bar = document.createElement("div"); bar.className = "np-bar";
      [["All", function () { return lanes.map(function (l) { return l.key; }); }], ["None", function () { return []; }]].forEach(function (b) {
        var x = document.createElement("button"); x.type = "button"; x.textContent = b[0];
        x.addEventListener("click", function () { post({ notify_lanes: b[1]() }).then(function (d) { chosen = d.notify_lanes; drawFilter(); }).catch(function () {}); });
        bar.appendChild(x);
      });
      var note = document.createElement("span"); note.className = "np-note"; note.textContent = "Applies to desktop and Telegram. Alerts always show in the log.";
      panel.appendChild(bar); panel.appendChild(note);
    }
    fb.addEventListener("click", function (e) { e.stopPropagation(); panel.hidden = !panel.hidden; });
    document.addEventListener("click", function (e) { if (!panel.hidden && !panel.contains(e.target)) panel.hidden = true; });
    function showNotif(on) {
      nb.textContent = on ? "🔔 Notifications on" : "🔕 Notifications off";
      nb.title = "Desktop notifications for new alerts: " + (on ? "on" : "off") + ". Click to turn " + (on ? "off" : "on") + ".";
      nb.dataset.on = on ? "1" : "0";
    }
    nb.addEventListener("click", function () {
      var want = nb.dataset.on !== "1";
      fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ desktop_notify: want }) })
        .then(function (r) { return r.json(); }).then(function (d) { showNotif(!!d.desktop_notify); }).catch(function () {});
    });
    showNotif(false); nb.disabled = true;
    fetch("/api/settings", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) {
        showNotif(!!d.desktop_notify); nb.disabled = false;
        chosen = d.notify_lanes || []; lanes = d.lanes || []; if (lanes.length) { fb.hidden = false; drawFilter(); }
      }).catch(function () { nb.hidden = true; });
    header.appendChild(nb);
    header.appendChild(fb);
    header.appendChild(panel);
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
