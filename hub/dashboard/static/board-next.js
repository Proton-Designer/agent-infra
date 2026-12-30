/* The new Board's tabs (Board, Owners, Settings). Owner menus are native popovers: this places them, keeps the open one open when
   a press redraws the page, and keeps the keyboard where it was. Also: parts of a domain open and close. nav.js runs this again
   on every visit and takes the listeners away on leaving; on a full load it runs once. */
(function () {
  "use strict";
  var menu = "", last = "", opened = {};
  function $(id) { return document.getElementById(id); }
  function button(pop) { return document.querySelector('[popovertarget="' + pop.id + '"]'); }
  // Where the open menu stands goes into a sheet of its own, never into a style attribute: htmx carries that attribute over to the
  // element with the same id when it redraws, and the content policy refuses it.
  var sheet = window.__boardSheet;
  if (!sheet) {
    sheet = window.__boardSheet = new CSSStyleSheet();
    document.adoptedStyleSheets = document.adoptedStyleSheets.concat(sheet);
  }
  function put(pop, rules) { sheet.replaceSync("#" + CSS.escape(pop.id) + ":popover-open{" + rules + "}"); }
  function place(pop) {
    var b = button(pop); if (!b) return;
    var q = b.getBoundingClientRect(), vw = document.documentElement.clientWidth, vh = window.innerHeight;
    var w = Math.min(Math.max(q.width, 260), vw - 24), bar = document.querySelector(".tabbar");
    var end = vh - (bar && bar.offsetHeight ? bar.offsetHeight + 22 : 12);
    var at = pop.scrollTop;
    put(pop, "width:" + w + "px;max-height:none");
    var h = pop.scrollHeight + 2, below = end - q.bottom - 6, above = q.top - 18;
    var down = below >= Math.min(h, above), room = Math.max(180, down ? below : above);
    var left = Math.max(12, Math.min(q.right - w, vw - w - 12));
    var top = down ? q.bottom + 6 : Math.max(12, q.top - Math.min(h, room) - 6);
    put(pop, "width:" + w + "px;max-height:" + room + "px;left:" + left + "px;top:" + top + "px");
    pop.scrollTop = at;
  }
  function isOpen(pop) { try { return pop.matches(":popover-open"); } catch (e) { return false; } }
  // toggle does not bubble: caught on the way down
  document.addEventListener("toggle", function (e) {
    var pop = e.target;
    if (!pop.classList || !pop.classList.contains("n-pop")) return;
    var b = button(pop), open = isOpen(pop);
    if (b) b.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      var again = menu === pop.id;
      menu = pop.id;
      place(pop);
      var first = pop.querySelector("input");
      if (!again && first) first.focus({ preventScroll: true });
    } else if (pop.isConnected) {
      if (menu === pop.id) menu = "";
      // a menu opened again after a redraw has no invoker for the browser to hand the keyboard back to
      var at = document.activeElement;
      if (b && (!at || at === document.body || pop.contains(at))) b.focus({ preventScroll: true });
    }
  }, true);
  window.addEventListener("scroll", function (e) {
    var pop = menu && $(menu);
    if (pop && !pop.contains(e.target)) place(pop);
  }, true);
  window.addEventListener("resize", function () { var pop = menu && $(menu); if (pop) place(pop); });
  // one press at a time: a second tick while the first is on its way would be lost with the redraw (htmx marks who is asking)
  document.addEventListener("click", function (e) {
    if (document.querySelector("#bn-root .htmx-request") && e.target.closest && e.target.closest("#bn-root input[type=checkbox], #bn-root .n-pop button, #bn-root .n-sw")) {
      e.preventDefault(); e.stopPropagation(); return;
    }
    var t = e.target.closest && e.target.closest("[data-toggle]");
    if (!t) return;
    var sub = $(t.getAttribute("data-toggle")); if (!sub) return;
    var show = sub.hidden;
    sub.hidden = !show;
    opened[sub.id] = show;
    t.setAttribute("aria-expanded", show ? "true" : "false");
    if (show && t.classList.contains("n-split")) { var input = sub.querySelector(".n-add input[type=text]"); if (input) input.focus(); }
  }, true);
  document.addEventListener("htmx:beforeSwap", function () { last = document.activeElement ? document.activeElement.id : ""; });
  document.addEventListener("htmx:afterSettle", function () {
    Object.keys(opened).forEach(function (id) {
      var sub = $(id), t = document.querySelector('[data-toggle="' + id + '"]');
      if (!sub || !t) return;
      sub.hidden = !opened[id];
      t.setAttribute("aria-expanded", opened[id] ? "true" : "false");
    });
    var pop = menu && $(menu);
    if (pop && !isOpen(pop) && pop.showPopover) pop.showPopover();
    else if (!pop) menu = "";
    if (pop) place(pop);
    if (!last) return;
    var el = $(last);
    if (!el) el = $(last.replace("-lead-", "-"));  // "Make lead" is gone once it did: its row's box
    if (!el && pop) el = pop.querySelector("input");
    if (!el) { var ask = $("ask-no"); el = ask || null; }
    if (el) el.focus({ preventScroll: true });
    last = "";
  });
})();
