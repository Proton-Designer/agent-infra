/* The Board page: a link in the setup checklist opens the part it points at (not every browser does that by itself).
   Delegated and wired once: nav.js runs a screen's scripts again on every visit, and htmx replaces the page body. */
(function () {
  "use strict";
  if (window.__boardWired) return;
  window.__boardWired = true;
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest('#board-root a[href^="#setup-"]');
    var part = a && document.getElementById(a.getAttribute("href").slice(1));
    if (part && part.tagName === "DETAILS") part.open = true;
  });
})();
