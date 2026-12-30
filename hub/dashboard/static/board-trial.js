/* The Trial tab: after a press the thing pressed is often gone, so the answer names where the keyboard goes (data-focus). Runs
   after board-next.js, which keeps the place by id for the rest. */
(function () {
  "use strict";
  document.addEventListener("htmx:afterSettle", function () {
    var root = document.getElementById("board-root");
    var want = root && root.getAttribute("data-focus");
    if (!want) return;
    root.removeAttribute("data-focus");
    var el = document.getElementById(want) || document.getElementById("h-results");
    if (el) el.focus({ preventScroll: true });
  });
})();
