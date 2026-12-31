/* The Board page: a link in the setup checklist opens the part it points at (not every browser does that by itself).
   Delegated: nav.js runs this again on every visit and takes the listener away on leaving; htmx replaces the page body. */
(function () {
  "use strict";
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest('#board-root a[href^="#setup-"]');
    var part = a && document.getElementById(a.getAttribute("href").slice(1));
    if (part && part.tagName === "DETAILS") part.open = true;
  });
  // a question is a dialog: Escape, Cancel and a click beside it are no (nothing was written yet)
  var from = "";
  function show() { var d = document.querySelector("#board-root dialog[data-open]"); if (d && !d.open) { d.showModal(); (d.querySelector("button.primary") || d.querySelector("[data-close]")).focus(); } }
  function shut(d) {
    d.close(); d.removeAttribute("data-open");
    var f = from && document.querySelector('#board-root form[hx-post="' + from + '"]:not(dialog form) button[type=submit]'); if (f) f.focus({ preventScroll: true });
  }
  show();
  document.addEventListener("htmx:beforeRequest", function (e) { var f = e.detail.elt; if (f.closest && f.closest("#board-root") && !f.closest("dialog")) from = f.getAttribute("hx-post") || ""; });
  document.addEventListener("htmx:afterSettle", show);
  document.addEventListener("click", function (e) {
    var d = e.target.closest && e.target.closest("#board-root dialog"); if (!d) return;
    var r = d.getBoundingClientRect(), beside = e.target === d && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom);
    if (beside || e.target.closest("[data-close]")) { e.preventDefault(); e.stopPropagation(); shut(d); }
  }, true);
  document.addEventListener("cancel", function (e) { if (e.target.closest && e.target.closest("#board-root")) { e.preventDefault(); shut(e.target); } }, true);
})();
