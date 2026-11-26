/* TASK-203: the machine popover. Rows live in .machines (refetched every 30 s); the popover (#mpop) is outside them, so a refresh only
   re-copies its content and never closes it. Esc and a click outside close it; focus returns to the row. */
(function () {
  "use strict";
  var pop = document.getElementById("mpop"), open = null, opener = null;
  if (!pop) return;
  function fill() {
    var scope = opener && opener.closest(".machines"), tpl = scope && scope.querySelector('template[data-for="' + open + '"]');
    if (!tpl) return false;
    pop.replaceChildren(tpl.content.cloneNode(true));
    return true;
  }
  function mark() {
    document.querySelectorAll(".machines [data-machine]").forEach(function (b) {
      b.setAttribute("aria-expanded", b.getAttribute("data-machine") === open ? "true" : "false");
    });
  }
  function close(focus) {
    if (!open) return;
    var host = open, from = opener && opener.closest(".machines");
    open = null; opener = null; pop.hidden = true; pop.replaceChildren(); mark();
    if (focus && from) { var b = from.querySelector('[data-machine="' + host + '"]'); if (b) b.focus(); }
  }
  function show(btn) {
    open = btn.getAttribute("data-machine"); opener = btn;
    if (!fill()) { open = null; return; }
    pop.setAttribute("aria-label", (btn.querySelector(".mname") || btn).textContent.trim() + " details");
    pop.hidden = false; mark(); pop.focus();
  }
  document.addEventListener("click", function (e) {
    var btn = e.target.closest(".machines [data-machine]");
    if (btn) { if (open === btn.getAttribute("data-machine")) close(true); else show(btn); return; }
    if (open && !pop.contains(e.target)) close(false);
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && open) { e.preventDefault(); close(true); } });
  // a refresh replaces the row buttons: remember which one had keyboard focus and give it back
  var focused = null;
  document.body.addEventListener("htmx:beforeSwap", function (e) {
    var box = e.target, el = document.activeElement;
    if (box.classList && box.classList.contains("machines") && box.contains(el)) focused = { box: box, host: el.getAttribute("data-machine") };
  });
  document.body.addEventListener("htmx:afterSwap", function (e) {
    var box = e.target;
    if (!box.classList || !box.classList.contains("machines")) return;
    if (focused && focused.box === box) {
      var was = box.querySelector('[data-machine="' + focused.host + '"]');
      focused = null;
      if (was) was.focus();
    }
    if (!open) return;
    if (opener && !box.contains(opener) && opener.isConnected) { mark(); return; }  // the other menu's copy refreshed
    var next = box.querySelector('[data-machine="' + open + '"]');
    if (next) { opener = next; var keep = pop.contains(document.activeElement); fill(); mark(); if (keep) pop.focus(); } else close(false);
  });
})();
