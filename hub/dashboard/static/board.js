/* The Board page: a link in the setup checklist opens the part it points at (not every browser does that by itself).
   Delegated: nav.js runs this again on every visit and takes the listener away on leaving; htmx replaces the page body. */
(function () {
  "use strict";
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest('#board-root a[href^="#setup-"]');
    var part = a && document.getElementById(a.getAttribute("href").slice(1));
    if (part && part.tagName === "DETAILS") part.open = true;
  });
})();
