/* The top bar's ask bar, on every page: clear it after a send, and keep the answer under the bar up to date. It never takes
   focus on its own, so Chat's message box keeps its keys. */
(function () {
  "use strict";
  var doc = document;
  doc.addEventListener("htmx:afterRequest", function (e) {
    var f = e.target;
    if (!f || f.id !== "hm-cmd" || !e.detail.successful) return;
    var ta = f.querySelector("textarea"), ok = !doc.querySelector("#hm-reply .hm-reply.err");
    if (ta && ok) { ta.value = ""; ta.dispatchEvent(new Event("input", { bubbles: true })); ta.focus(); }
  });
  /* away from Home nothing is shown until something was sent from here */
  setInterval(function () {
    var box = doc.querySelector("#hm-reply.top-reply");
    if (box && box.firstElementChild && window.htmx && !doc.hidden) window.htmx.trigger(box, "refresh");
  }, 8000);
})();
