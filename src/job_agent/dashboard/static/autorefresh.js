// Lightweight dashboard auto-refresh (served from the dashboard itself; no inline script, no third party).
// Every 60 s, while the tab is visible: (1) the refresh status panel (#refresh-panel: last/next refresh, progress,
// new jobs, blocking reason) is swapped in place, unless the pointer focus is inside it; (2) ask /api/changes whether applications, resumes or outreach records
// changed. If they did: reload in place (scroll position kept) only when it cannot lose anything: no field
// focused, no form edited since load, no text selected, no form being submitted. Otherwise show a small
// "New records" banner and let the user refresh. Nothing is ever submitted by this script.
(function () {
  "use strict";
  var POLL_MS = 60000;
  var body = document.body;
  if (!body) { return; }
  var known = body.getAttribute("data-changes") || "";
  var dirty = false;
  var submitting = false;
  var pending = false;

  try {
    var y = sessionStorage.getItem("autorefresh-scroll");
    if (y !== null) { sessionStorage.removeItem("autorefresh-scroll"); window.scrollTo(0, parseInt(y, 10) || 0); }
  } catch (e) { /* storage unavailable: ignore */ }

  document.addEventListener("input", function (ev) {
    if (ev.target && ev.target.form) { dirty = true; }
  }, true);
  document.addEventListener("change", function (ev) {
    if (ev.target && ev.target.form) { dirty = true; }
  }, true);
  document.addEventListener("submit", function () { submitting = true; }, true);

  function busy() {
    var a = document.activeElement;
    var tag = a ? a.tagName : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (a && a.isContentEditable)) { return true; }
    var sel = window.getSelection ? String(window.getSelection()) : "";
    return dirty || submitting || sel.length > 0;
  }

  function reload() {
    try { sessionStorage.setItem("autorefresh-scroll", String(window.scrollY || 0)); } catch (e) { /* ignore */ }
    window.location.reload();
  }

  function showBanner() {
    var b = document.getElementById("autorefresh");
    if (b) { b.style.display = "flex"; }
  }

  var go = document.getElementById("autorefresh-go");
  if (go) {
    go.addEventListener("click", function () {
      if (dirty && !window.confirm("Reload and discard what you typed on this page?")) { return; }
      reload();
    });
  }

  function updatePanel() {
    var panel = document.getElementById("refresh-panel");
    if (!panel) { return; }
    if (panel.contains(document.activeElement) && document.activeElement !== document.body) { return; }
    var back = panel.getAttribute("data-back") || "/";
    fetch("/partials/refresh?back=" + encodeURIComponent(back), { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) {
        if (html === null || submitting) { return; }
        if (panel.contains(document.activeElement) && document.activeElement !== document.body) { return; }
        panel.innerHTML = html;          // our own server-rendered fragment (escaped by Jinja2)
      })
      .catch(function () { /* dashboard restarting: next time */ });
  }

  function poll() {
    if (document.hidden || submitting) { return; }
    updatePanel();
    fetch("/api/changes", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.token || !known) { return; }
        if (d.token !== known) { pending = true; }
        if (!pending) { return; }
        if (busy()) { showBanner(); } else { reload(); }
      })
      .catch(function () { /* dashboard restarting or offline: try again next time */ });
  }

  setInterval(poll, POLL_MS);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) { poll(); } });
})();
