/* TASK-198: Loose tasks Pipeline/List switch is client-side (Pipeline = "board", the default). The fragment renders BOTH views once; #loose[data-view] decides which one shows,
   so a switch is one attribute change (no request, no re-render, the toolbar never moves). The choice is remembered in localStorage.
   #loose itself is never swapped, so its data-view survives every refetch (filters, SSE refresh); the radios are re-synced after a swap. */
/* ALL-TASKS-STACKS: the team filter is remembered the same way (it goes with the first request as a field of the placeholder form), and
   the stacks / stale folds the owner opened stay open across refetches. */
(function () {
  "use strict";
  var KEY = "loose.view", root = document.getElementById("loose");
  if (!root) return;
  function load() { try { var v = localStorage.getItem(KEY); return v === "board" || v === "list" ? v : ""; } catch (e) { return ""; } }
  function save(v) { try { localStorage.setItem(KEY, v); } catch (e) { /* private mode: the choice just is not remembered */ } }
  var TEAM = "loose.team", open = {};
  function rememberedTeam() { try { return localStorage.getItem(TEAM) || ""; } catch (e) { return ""; } }
  var first = root.querySelector("form.t-loosef");
  if (first && rememberedTeam()) {
    var field = document.createElement("input");
    field.type = "hidden"; field.name = "team"; field.value = rememberedTeam();
    first.appendChild(field);
  }
  // a card is a button: Enter and Space open it (a deck is a <summary>, which does that itself)
  root.addEventListener("keydown", function (e) {
    var card = e.target.matches && e.target.matches(".lcard[data-drawer]") ? e.target : null;
    if (card && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); card.click(); }
  });
  root.addEventListener("toggle", function (e) {
    var key = e.target.getAttribute && e.target.getAttribute("data-key");
    if (key) open[key] = e.target.open;
  }, true);
  function reopen() {
    root.querySelectorAll("details[data-key]").forEach(function (d) { if (open[d.getAttribute("data-key")]) d.open = true; });
  }
  function sync() {
    var v = root.getAttribute("data-view") || "board";
    root.querySelectorAll('#loose-view input[name="view"]').forEach(function (r) { r.checked = r.value === v; });
  }
  function set(v, fade) {
    root.setAttribute("data-view", v);
    sync();
    if (fade) {  // a short opacity fade of the content only; the media query in teams.css switches it off for reduced motion
      root.classList.remove("lfade"); void root.offsetWidth; root.classList.add("lfade");
      clearTimeout(set._t); set._t = setTimeout(function () { root.classList.remove("lfade"); }, 200);  // drop it after the 120 ms fade, or every later filter change / live refresh replays it (a blink)
    }
  }
  root.setAttribute("data-view", load() || "board");  // before the fragment arrives: no flash of the wrong view
  root.addEventListener("change", function (e) {
    var t = e.target;
    if (t && t.name === "view" && t.closest("#loose-view")) { e.stopPropagation(); save(t.value); set(t.value, true); }
    if (t && t.name === "team") { try { localStorage.setItem(TEAM, t.value); } catch (err) { /* not remembered */ } }
  });
  // each column scrolls by itself, and a redraw draws it anew: keep the card at the top of it where it was (else the place)
  var places = {};
  function column(stage) { return root.querySelector('.t-lboard .col[data-stage="' + stage + '"]'); }
  function top(col) { var head = col.querySelector("header"); return (head || col).getBoundingClientRect().bottom; }
  function hold() {
    places = {};
    root.querySelectorAll(".t-lboard .col[data-stage]").forEach(function (col) {
      if (!col.scrollTop) return;
      var line = top(col), card = Array.prototype.find.call(col.querySelectorAll(".lcard[data-task]"), function (c) { return c.getClientRects().length && c.getBoundingClientRect().bottom > line; });
      places[col.getAttribute("data-stage")] = { y: col.scrollTop, id: card ? card.getAttribute("data-task") : "", off: card ? card.getBoundingClientRect().top - line : 0 };
    });
  }
  function put() {
    Object.keys(places).forEach(function (stage) {
      var col = column(stage), p = places[stage];
      if (!col) return;
      col.scrollTop = p.y;
      var card = p.id && col.querySelector('.lcard[data-task="' + p.id + '"]');
      if (card && card.getClientRects().length) col.scrollTop += card.getBoundingClientRect().top - top(col) - p.off;
    });
  }
  document.body.addEventListener("htmx:beforeSwap", function (e) { if (e.detail.target === root) hold(); });
  document.body.addEventListener("htmx:afterSwap", function (e) { if (e.target === root) { sync(); reopen(); put(); } });
})();
