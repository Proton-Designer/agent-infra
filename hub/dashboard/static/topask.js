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
  /* a phone: the button beside Search shows the bar as a sheet; Escape or a tap outside puts it away */
  function sheet(open) {
    var box = doc.querySelector(".top-ask"), btn = doc.querySelector(".ask-open");
    if (!box || !btn) return;
    box.classList.toggle("open", open); btn.setAttribute("aria-expanded", open ? "true" : "false");
    var ta = box.querySelector("textarea");
    if (open && ta) ta.focus();
  }
  doc.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest(".ask-open");
    if (btn) sheet(btn.getAttribute("aria-expanded") !== "true");
    else if (e.target.closest && !e.target.closest(".top-ask")) sheet(false);
  });
  doc.addEventListener("keydown", function (e) { if (e.key === "Escape") sheet(false); });
  doc.addEventListener("hub:leave", function () { sheet(false); });
  /* away from Home nothing is shown until something was sent from here: other scripts ask #hm-reply to refresh on every hub event */
  doc.addEventListener("htmx:beforeRequest", function (e) {
    var box = e.detail.elt;
    if (box && box.id === "hm-reply" && box.classList.contains("top-reply") && !box.firstElementChild) e.preventDefault();
  });
  setInterval(function () {
    var box = doc.querySelector("#hm-reply.top-reply");
    if (box && box.firstElementChild && window.htmx && !doc.hidden) window.htmx.trigger(box, "refresh");
  }, 8000);
})();
