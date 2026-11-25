/* TASK-130: filter box + keyboard navigation for the Rooms and DMs list and the New DM picker (no inline script: CSP). */
(function () {
  var root = document.getElementById("rooms") || document.getElementById("picker");
  var box = document.getElementById("rl-filter");
  if (!root || !box) return;
  var none = root.querySelector(".rl-none");
  function rows() { return Array.prototype.slice.call(root.querySelectorAll(".rl-row")); }
  function visible() { return rows().filter(function (r) { return !r.hidden; }); }
  function select(row) {
    rows().forEach(function (r) { r.classList.remove("sel"); });
    if (row) { row.classList.add("sel"); row.scrollIntoView({ block: "nearest" }); }
  }
  function apply() {
    var q = box.value.trim().toLowerCase(), words = q ? q.split(/\s+/) : [];
    rows().forEach(function (r) {
      var hay = r.getAttribute("data-q") || "";
      r.hidden = !words.every(function (w) { return hay.indexOf(w) !== -1; });
    });
    root.querySelectorAll(".rl-sec").forEach(function (s) {
      var any = s.querySelector(".rl-row:not([hidden])");
      s.hidden = !any && (q !== "" || !s.querySelector(".rl-row"));
      if (q && s.tagName === "DETAILS" && any) s.open = true;  // a match inside the Archive opens it
    });
    if (none) none.hidden = visible().length > 0 || !q;
    select(q ? visible()[0] : null);
  }
  box.addEventListener("input", apply);
  document.addEventListener("keydown", function (e) {
    var t = e.target, typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
    if (e.key === "/" && !typing && !e.metaKey && !e.ctrlKey) { e.preventDefault(); box.focus(); return; }
    if (e.key === "Escape" && t === box) { box.value = ""; apply(); box.blur(); return; }
    if (typing && t !== box) return;
    var v = visible();
    if (!v.length) return;
    var i = v.findIndex(function (r) { return r.classList.contains("sel"); });
    if (e.key === "ArrowDown") { e.preventDefault(); select(v[Math.min(v.length - 1, i + 1)]); }
    else if (e.key === "ArrowUp") { e.preventDefault(); select(v[Math.max(0, i - 1)]); }
    else if (e.key === "Enter" && i >= 0 && (t === box || !typing)) {
      var a = v[i].querySelector("a"); if (a) { e.preventDefault(); window.location.href = a.href; }
    }
  });
  // ---- TASK-187: remembered open/closed sections, checkboxes + sticky action bar, in-page dialog (no alert/confirm)
  var store = { get: function (k) { try { return window.localStorage.getItem(k); } catch (e) { return null; } },
                set: function (k, v) { try { window.localStorage.setItem(k, v); } catch (e) { /* private mode: the choice is just not remembered */ } } };
  root.querySelectorAll("details.rl-fold").forEach(function (d) {
    var key = "rl.open." + d.getAttribute("data-sec");
    if (store.get(key) === "1") d.open = true;
    d.addEventListener("toggle", function () { store.set(key, d.open ? "1" : "0"); });
  });
  var bar = document.getElementById("rl-bar"), nEl = document.getElementById("rl-n");
  function checks() { return Array.prototype.slice.call(root.querySelectorAll(".rl-check")); }
  function picked() { return checks().filter(function (c) { return c.checked; }); }
  function refresh() {
    var p = picked(), any = p.length > 0;
    if (bar) bar.hidden = !any;
    if (nEl) nEl.textContent = String(p.length);
    var arch = p.filter(function (c) { return c.getAttribute("data-archived") === "1"; }).length;
    var un = document.getElementById("rl-b-unarchive"), ar = document.getElementById("rl-b-archive");
    if (un) un.hidden = arch === 0;  // Unarchive only when something archived is in the selection
    if (ar) ar.hidden = arch === p.length;  // Archive only when something unarchived is
    root.querySelectorAll(".rl-row").forEach(function (r) { var c = r.querySelector(".rl-check"); r.classList.toggle("picked", !!(c && c.checked)); });
    root.querySelectorAll(".rl-selall").forEach(function (all) {
      var sec = all.closest(".rl-sec"), cs = Array.prototype.slice.call(sec.querySelectorAll(".rl-check")).filter(function (c) { return !c.closest(".rl-row").hidden; });
      var on = cs.filter(function (c) { return c.checked; }).length;
      all.checked = cs.length > 0 && on === cs.length; all.indeterminate = on > 0 && on < cs.length;
    });
  }
  root.addEventListener("click", function (e) {
    if (e.target.closest && e.target.closest(".rl-all")) e.stopPropagation();  // a checkbox inside a <summary> must not fold the section
  }, true);
  root.addEventListener("change", function (e) {
    var t = e.target;
    if (t.classList && t.classList.contains("rl-selall")) {
      var sec = t.closest(".rl-sec");
      sec.querySelectorAll(".rl-check").forEach(function (c) { if (!c.closest(".rl-row").hidden) c.checked = t.checked; });
    }
    if (t.classList && (t.classList.contains("rl-check") || t.classList.contains("rl-selall"))) refresh();
  });
  var clear = document.getElementById("rl-b-clear");
  if (clear) clear.addEventListener("click", function () { checks().forEach(function (c) { c.checked = false; }); refresh(); });
  var dlg = document.getElementById("rl-dlg");
  function openDlg() { if (dlg && !dlg.open) { if (dlg.showModal) dlg.showModal(); else dlg.setAttribute("open", ""); } }
  function closeDlg() { if (dlg && dlg.open) { if (dlg.close) dlg.close(); else dlg.removeAttribute("open"); } }
  document.body.addEventListener("htmx:afterSwap", function (e) {
    if (e.detail && e.detail.target && e.detail.target.id === "rl-dlg-body") openDlg();
  });
  document.addEventListener("click", function (e) {
    if (e.target.closest && e.target.closest("[data-rl-close]")) closeDlg();
    else if (e.target === dlg) closeDlg();  // a click on the backdrop
  });
  refresh();
  document.body.addEventListener("htmx:afterRequest", function (e) {
    var h = e.detail && e.detail.xhr && e.detail.xhr.getResponseHeader("HX-Redirect");
    if (h) window.location.href = h;
  });
})();
