/* R8: the layer tree. The Agents list stays closed until this viewer opens it, and it can be filtered. htmx replaces the
   whole editor after a change, so the state is put back after every swap. Without this script the lists still open. */
(function () {
  "use strict";
  var KEY = "rules.agents.open";
  function box() { return document.querySelector(".r-agents"); }
  function stored() { try { return window.localStorage.getItem(KEY) === "1"; } catch (e) { return false; } }
  function store(open) { try { window.localStorage.setItem(KEY, open ? "1" : "0"); } catch (e) { /* not kept */ } }
  // only ever opens: the server opens it itself when the selected agent is nowhere else in the tree
  function restore() { var d = box(); if (d && stored()) d.open = true; }
  function filter(input) {
    var d = input.closest(".r-agents"), want = input.value.trim().toLowerCase(), shown = 0;
    Array.prototype.forEach.call(d.querySelectorAll("a[data-layer]"), function (a) {
      var hit = (a.textContent + " " + a.getAttribute("data-layer").slice(6)).toLowerCase().indexOf(want) >= 0;
      a.hidden = !hit;
      if (hit) shown += 1;
    });
    d.querySelector(".r-none").hidden = shown > 0;
  }
  document.addEventListener("input", function (e) {
    if (e.target.classList && e.target.classList.contains("r-filter")) filter(e.target);
  });
  // the viewer's own click or key press, not the `toggle` event (that also fires for a list the server rendered open)
  document.addEventListener("click", function (e) {
    var s = e.target.closest ? e.target.closest(".r-agents > summary") : null;
    if (s) store(!s.parentNode.open); // saved at once: this runs before the browser flips it, and a reload may follow
  });
  document.addEventListener("htmx:afterSettle", restore);
  restore();
})();
