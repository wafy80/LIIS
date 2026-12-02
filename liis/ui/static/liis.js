/* LIIS UI: minimal vanilla JS (Fetch API). No inline scripts (CSP). */
(function () {
  "use strict";
  var csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";

  function toast(message, ok) {
    var el = document.getElementById("toast");
    if (!el) { return; }
    el.textContent = message;
    el.className = "flash " + (ok ? "ok" : "error");
    window.setTimeout(function () { el.className = "flash hidden"; }, 6000);
  }

  // Confirm dialogs for destructive buttons/forms.
  document.addEventListener("click", function (ev) {
    var t = ev.target.closest("[data-confirm]");
    if (t && t.tagName === "BUTTON" && !window.confirm(t.getAttribute("data-confirm"))) {
      ev.preventDefault();
    }
  });
  document.addEventListener("submit", function (ev) {
    var f = ev.target;
    var msg = f.getAttribute && f.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) { ev.preventDefault(); return; }

    // AJAX start/stop/recycle from the dashboard table.
    if (f.classList && f.classList.contains("js-action")) {
      ev.preventDefault();
      var btn = f.querySelector("button");
      btn.disabled = true;
      fetch(f.action, {
        method: "POST",
        headers: { "X-CSRF-Token": csrf, "X-Requested-With": "fetch" },
        credentials: "same-origin"
      }).then(function (r) {
        if (r.status === 401) { window.location.href = "/login"; return null; }
        return r.json();
      }).then(function (data) {
        if (data) { toast(data.message, data.ok); refresh(); }
      }).catch(function (e) { toast(String(e), false); })
        .then(function () { btn.disabled = false; });
      return;
    }

    // Long-running deploy: disable the button and show a hint.
    if (f.id === "new-app-form") {
      var b = f.querySelector('button[type="submit"]');
      if (b) { b.disabled = true; }
      toast(f.getAttribute("data-busy-text") || "Working...", true);
    }
  });

  // Dashboard auto refresh (server-rendered rows fetched as HTML).
  var table = document.getElementById("apps-table");
  function refresh() {
    if (!table) { return; }
    fetch(table.getAttribute("data-refresh"), {
      credentials: "same-origin", headers: { "X-Requested-With": "fetch" }
    }).then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) {
        if (html) { document.getElementById("apps-body").innerHTML = html; }
      }).catch(function () { /* ignore transient errors */ });
  }
  if (table) { window.setInterval(refresh, 10000); }

  // Log viewer.
  var kind = document.getElementById("log-kind");
  var btnRefresh = document.getElementById("log-refresh");
  function loadLogs() {
    fetch(kind.getAttribute("data-url") + "?kind=" + encodeURIComponent(kind.value) + "&lines=200", {
      credentials: "same-origin", headers: { "X-Requested-With": "fetch" }
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (d.message) { toast(d.message, false); return; }
      document.getElementById("log-deploy").textContent = d.deploy || "(empty)";
      document.getElementById("log-unit").textContent = d.unit || "(empty)";
    }).catch(function (e) { toast(String(e), false); });
  }
  if (kind && btnRefresh) {
    btnRefresh.addEventListener("click", loadLogs);
    kind.addEventListener("change", loadLogs);
  }
})();
