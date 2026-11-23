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
  document.body.addEventListener("htmx:afterRequest", function (e) {
    var h = e.detail && e.detail.xhr && e.detail.xhr.getResponseHeader("HX-Redirect");
    if (h) window.location.href = h;
  });
})();
