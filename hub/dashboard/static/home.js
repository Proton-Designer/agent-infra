/* Home (TASK-171): clear the command bar after a successful send, and keep its reply panel in step with the SSE-driven refresh. */
(function () {
  "use strict";
  var doc = document;
  doc.body.addEventListener("htmx:afterRequest", function (e) {
    var f = e.target;
    if (!f || f.id !== "hm-cmd" || !e.detail.successful) return;
    var ta = f.querySelector("textarea"), ok = !doc.querySelector("#hm-reply .hm-reply.err");
    if (ta && ok) { ta.value = ""; ta.dispatchEvent(new Event("input", { bubbles: true })); ta.focus(); }
  });
})();
