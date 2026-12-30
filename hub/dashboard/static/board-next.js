/* The new Board's tabs (Board, Owners, Settings). Owner menus are native popovers: this places them, keeps the open one open when
   a press redraws the page, and keeps the keyboard where it was. Also: parts of a domain open and close. nav.js runs this again
   on every visit and takes the listeners away on leaving; on a full load it runs once. */
(function () {
  "use strict";
  var menu = "", last = "", opened = {}, typed = {}, geo = null, frame = 0;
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
  // Measured when it opens, on resize and after a redraw. A scroll of the page only moves it: no new measuring.
  function move(pop) {
    var b = button(pop); if (!b || !geo || geo.id !== pop.id) return;
    var q = b.getBoundingClientRect(), vw = document.documentElement.clientWidth;
    var left = Math.max(12, Math.min(q.right - geo.w, vw - geo.w - 12));
    // above its button it hangs by its lower edge, so a search that shortens it leaves it in place
    var edge = geo.down ? "top:" + (q.bottom + 6) + "px;bottom:auto" : "top:auto;bottom:" + Math.max(12, Math.min(window.innerHeight - q.top + 6, window.innerHeight - 12 - pop.offsetHeight)) + "px";
    put(pop, "visibility:visible;width:" + geo.w + "px;max-height:" + geo.room + "px;left:" + left + "px;" + edge);
  }
  function place(pop) {
    var b = button(pop); if (!b) return;
    var q = b.getBoundingClientRect(), vw = document.documentElement.clientWidth, vh = window.innerHeight;
    var w = Math.min(Math.max(q.width, 260), vw - 24), bar = document.querySelector(".tabbar");
    var end = vh - (bar && bar.offsetHeight ? bar.offsetHeight + 22 : 12);
    var at = pop.scrollTop;
    // visible also while measuring: a menu hidden for that moment loses the focus inside it
    put(pop, "visibility:visible;width:" + w + "px;max-height:none");
    var h = pop.scrollHeight + 2, below = end - q.bottom - 6, above = q.top - 18;
    var down = below >= Math.min(h, above), room = Math.max(180, down ? below : above);
    geo = { id: pop.id, w: w, room: room, down: down };
    move(pop);
    pop.scrollTop = at;
  }
  // The search box of a menu (this page's and the Home filter's): the rows with a data-name, their titles, "nobody"
  function filter(pop) {
    var box = pop.querySelector("[data-find]"); if (!box) return;
    var q = box.value.trim().toLowerCase(), found = 0;
    pop.querySelectorAll("[data-name]").forEach(function (row) { var on = row.getAttribute("data-name").indexOf(q) >= 0; row.hidden = !on; if (on) found++; });
    pop.querySelectorAll(".n-gl").forEach(function (title) {
      var any = false;
      for (var row = title.nextElementSibling; row && !row.classList.contains("n-gl") && row.tagName !== "P"; row = row.nextElementSibling) any = any || !row.hidden;
      title.hidden = !any;
    });
    var none = pop.querySelector("[data-nobody]"); if (none) none.hidden = !(q && !found);
  }
  // on a touch screen the keyboard would jump up over the list: the first choice takes the focus there, not the search box
  function firstIn(pop) {
    return pop.querySelector(window.matchMedia("(pointer: coarse)").matches ? "input[type=checkbox], button" : "input");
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
      var first = firstIn(pop);
      if (!again && first) first.focus({ preventScroll: true });
    } else if (pop.isConnected) {
      if (menu === pop.id) menu = "";
      typed[pop.id] = "";
      var find = pop.querySelector("[data-find]"); if (find) { find.value = ""; filter(pop); }
      // a menu opened again after a redraw has no invoker for the browser to hand the keyboard back to
      var at = document.activeElement;
      if (b && (!at || at === document.body || pop.contains(at))) b.focus({ preventScroll: true });
    }
  }, true);
  window.addEventListener("scroll", function (e) {
    var pop = menu && $(menu);
    if (pop && !pop.contains(e.target) && !frame) frame = requestAnimationFrame(function () { frame = 0; move(pop); });
  }, true);
  // a wheel over the menu never scrolls the page behind it, also when the list is at an end or too short to scroll
  document.addEventListener("wheel", function (e) {
    var pop = e.target.closest && e.target.closest(".n-pop"); if (!pop) return;
    var ended = e.deltaY < 0 ? pop.scrollTop <= 0 : pop.scrollTop + pop.clientHeight >= pop.scrollHeight - 1;
    if (ended && e.cancelable) e.preventDefault();
  }, { passive: false });
  document.addEventListener("input", function (e) {
    if (!e.target.hasAttribute || !e.target.hasAttribute("data-find")) return;
    var pop = e.target.closest(".n-pop"); typed[pop.id] = e.target.value; filter(pop);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Enter" || !e.target.hasAttribute || !e.target.hasAttribute("data-find")) return;
    e.preventDefault();
    var left = e.target.closest(".n-pop").querySelectorAll("[data-name]:not([hidden])");
    if (left.length === 1) (left[0].querySelector("input[type=checkbox]") || left[0]).click();
  });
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
  document.addEventListener("htmx:afterSettle", function (e) {
    Object.keys(opened).forEach(function (id) {
      var sub = $(id), t = document.querySelector('[data-toggle="' + id + '"]');
      if (!sub || !t) return;
      sub.hidden = !opened[id];
      t.setAttribute("aria-expanded", opened[id] ? "true" : "false");
    });
    var pop = menu && $(menu);
    if (pop && !isOpen(pop) && pop.showPopover) pop.showPopover();
    else if (!pop) menu = "";
    if (pop) {
      var find = pop.querySelector("[data-find]"); if (find && typed[pop.id]) { find.value = typed[pop.id]; filter(pop); }
      // a poll elsewhere on the page is no redraw of this menu: nothing to measure
      if (e.target.contains(pop)) place(pop);
    }
    if (!last) return;
    var el = $(last);
    if (!el) el = $(last.replace("-lead-", "-"));  // "Make lead" is gone once it did: its row's box
    if (!el && pop) el = firstIn(pop);
    if (!el) { var ask = $("ask-no"); el = ask || null; }
    if (el) el.focus({ preventScroll: true });
    last = "";
  });
})();
