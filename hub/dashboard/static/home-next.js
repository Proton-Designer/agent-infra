/* The new Home (docs/board/DESIGN-B.md): what the server-rendered page and its panels need beyond htmx, the drawer of teams.js and
   the owner menus of board-next.js. A refresh never takes away what he is in the middle of; a refusal is shown where he pressed;
   the "Undo" line goes after 7 s; the keyboard stays in the panel and comes back to what opened it. */
(function () {
  "use strict";
  var doc = document, timer = 0, loading = false;
  function $(s, c) { return (c || doc).querySelector(s); }
  function all(s, c) { return Array.prototype.slice.call((c || doc).querySelectorAll(s)); }
  function drawer() { return $("#t-drawer"); }
  function openNow(el) { try { return el.matches(":popover-open"); } catch (e) { return false; } }
  function mine(url) { return (url || "").indexOf("/dashboard/home-next") === 0; }
  /* a press of the Board's made in a panel of this page (tap, question, item) is answered with this page: it says the same about itself */
  function fromHere(url) { return mine(url) || (url || "").indexOf("/dashboard/board-do/") === 0; }

  /* something is open or half written on the page: the 30 s refresh waits for the next turn */
  function busy() {
    var root = $("#hx-root"), d = drawer();
    if (!root) return false;
    if (d && !d.hidden) return true;
    if ($("dialog[open]")) return true;  /* a task */
    if ($("#hx-toast", root) || $(".htmx-request", root)) return true;
    if (all(".n-pop", root).some(openNow)) return true;
    return !!$("details[open]", root);
  }
  doc.addEventListener("htmx:beforeRequest", function (e) {
    if (e.target && e.target.id === "hx-root" && e.detail.requestConfig.verb === "get" && !e.detail.requestConfig.forced && busy() && !loading) e.preventDefault();
  });

  /* NEW-HOME: a press in Routing on a pad item redraws the pad; the two lists and their counts are drawn again with it */
  doc.addEventListener("htmx:afterRequest", function (e) {
    var el = e.detail && e.detail.elt, root = $("#hx-root");
    if (!root || !el || !el.closest || !el.closest("#h-routing") || !/\/home-next\/pad\//.test(e.detail.pathInfo.requestPath)) return;
    loading = true;
    window.htmx.trigger(root, "refresh");
    setTimeout(function () { loading = false; }, 0);
  });

  doc.addEventListener("htmx:configRequest", function (e) {
    if (!fromHere(e.detail.path)) return;
    var root = $("#hx-root"), d = drawer();
    if (root) {
      e.detail.headers["X-Home-Owner"] = root.getAttribute("data-owner") || "";
      e.detail.headers["X-Home-Part"] = root.getAttribute("data-part") || "";
    }
    if (d && d.contains(e.detail.elt)) e.detail.headers["X-Home-Panel"] = "1";
  });

  /* 4xx answers of a press carry the page or the panel as it is now, with why nothing happened */
  doc.addEventListener("htmx:beforeSwap", function (e) {
    var x = e.detail.xhr, path = e.detail.pathInfo && e.detail.pathInfo.requestPath;
    var source = e.detail.requestConfig && e.detail.requestConfig.elt;
    if (x && mine(path) && [404, 409, 422, 429].indexOf(x.status) >= 0 && (x.responseText.indexOf("hx-") >= 0 || x.responseText.indexOf('class="ph-c') >= 0)) { e.detail.shouldSwap = true; e.detail.isError = false; }
    /* one already on its way when he opened something */
    if (source && source.id === "hx-root" && e.detail.requestConfig.verb === "get" && !loading && busy()) e.detail.shouldSwap = false;
  });

  function refresh() {
    var root = $("#hx-root");
    if (!root || !window.htmx) return;
    loading = true;
    window.htmx.trigger(root, "refresh");
    setTimeout(function () { loading = false; }, 2000);
  }

  function toastClock() {
    var t = $("#hx-toast");
    clearTimeout(timer);
    if (t) timer = setTimeout(function () { var now = $("#hx-toast"); if (now) now.remove(); }, 7000);
  }

  /* a panel that was just loaded: the keyboard goes to its Close, unless it says where it should be */
  var inPanel = "";
  doc.addEventListener("htmx:beforeSwap", function (e) {
    var d = drawer();
    inPanel = d && d.contains(doc.activeElement) ? doc.activeElement.id : "";
  });
  doc.addEventListener("htmx:afterSettle", function (e) {
    var d = drawer();
    toastClock();
    if (!d || !e.target || !(e.target === d || d.contains(e.target) || e.target.id === "hx-panel")) return;
    var fresh = !inPanel;
    setTimeout(function () {
      if (fresh) d.scrollTop = 0;  /* teams.js focuses the first field, which may be far down */
      var at = inPanel && doc.getElementById(inPanel);
      if (at && d.contains(at)) at.focus({ preventScroll: true });
      else if (!d.contains(doc.activeElement) || /^(INPUT|TEXTAREA)$/.test(doc.activeElement.tagName)) {
        var x = $("#hx-close", d);
        if (x && $("[data-qa=new-project]", d)) x = $("#np-name", d);
        if (x) x.focus({ preventScroll: true });
      }
    }, 30);
  });

  function close() { var x = $("#hx-close"); if (x) x.click(); }

  /* a press in the panel that went through and answered the page: the panel has nothing left to say */
  doc.addEventListener("htmx:afterRequest", function (e) {
    var d = drawer(), c = e.detail.requestConfig;
    if (!d || !c || c.verb !== "post" || !e.detail.successful || !d.contains(c.elt)) return;
    if (e.detail.target && e.detail.target.id === "hx-root") close();
  });

  doc.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target : null;
    if (!t) return;
    var root = $("#hx-root");
    var sure = t.closest("[data-sure]");
    if (sure) {
      var box = $("#hx-sure"), del = $("#hx-del"), ask = sure.getAttribute("data-sure") === "open" && box.hidden;
      box.hidden = !ask;
      del.setAttribute("aria-expanded", ask ? "true" : "false");
      (ask ? $("#hx-keep") : del).focus();
      if (ask) box.scrollIntoView({ block: "nearest" });
      return;
    }
    var owner = t.closest("[data-show]");
    if (owner && root) {
      root.setAttribute("data-owner", owner.getAttribute("data-show"));
      var pop = owner.closest("[popover]"); if (pop && pop.hidePopover) pop.hidePopover();
      refresh();
      return;
    }
  });

  doc.addEventListener("keydown", function (e) {
    var d = drawer();
    if (!d || d.hidden) return;
    /* Escape closes an open menu first (the browser does that), not the panel under it */
    if (e.key === "Escape") {
      if (all(".n-pop", d).some(openNow)) e.stopPropagation();
      return;
    }
    if (e.key !== "Tab" || all(".n-pop", d).some(openNow)) return;
    var list = all("a[href],button,input:not([type=hidden]),select,textarea,summary", d).filter(function (x) { return x.offsetParent && !x.disabled; });
    if (!list.length) return;
    var first = list[0], end = list[list.length - 1];
    if (!d.contains(doc.activeElement)) { e.preventDefault(); first.focus(); }
    else if (e.shiftKey && doc.activeElement === first) { e.preventDefault(); end.focus(); }
    else if (!e.shiftKey && doc.activeElement === end) { e.preventDefault(); first.focus(); }
  }, true);

  /* the scratch pad: Enter adds, Shift+Enter is a new line; a redraw waits while something in it is open or being changed */
  function padBusy() {
    var list = $("#pad-list");
    if (!list) return false;
    return !!(all(".n-pop", list).some(openNow) || $("form.h-padform:not([hidden])", list) || $("details[open]", list) ||
      $(".htmx-request", list) || (doc.activeElement && doc.activeElement.id === "pad-delay"));
  }
  function byItself(d) { var c = d.requestConfig; return c && c.verb === "get" && c.elt && c.elt.id === "pad-list"; }
  doc.addEventListener("htmx:beforeRequest", function (e) {
    if (byItself(e.detail) && padBusy()) { e.preventDefault(); return; }
    /* chosen: the menu is done, and is not opened again on what is drawn anew */
    var c = e.detail.requestConfig, pop = c && c.elt && c.elt.closest && c.elt.closest(".h-padpop");
    if (pop && pop.hidePopover && openNow(pop)) pop.hidePopover();
  });
  doc.addEventListener("htmx:beforeSwap", function (e) {
    var x = e.detail.xhr, c = e.detail.requestConfig;
    if (byItself(e.detail) && padBusy()) { e.detail.shouldSwap = false; return; }
    if (x && c && (c.path || "").indexOf("/dashboard/home-next/pad") === 0 && x.status >= 400 && x.responseText.indexOf('id="pad-list"') >= 0) { e.detail.shouldSwap = true; e.detail.isError = false; }
  });
  doc.addEventListener("htmx:afterRequest", function (e) {
    var c = e.detail.requestConfig, box = $("#pad-text");
    if (!c || !c.elt || c.elt.id !== "pad-form" || !e.detail.xhr || e.detail.xhr.status !== 200 || !box) return;
    box.value = ""; box.focus({ preventScroll: true });
  });
  doc.addEventListener("keydown", function (e) {
    var t = e.target;
    if (e.key !== "Enter" || e.shiftKey || e.isComposing || !t || t.tagName !== "TEXTAREA" || !t.form || !t.form.classList.contains("h-padform")) return;
    e.preventDefault();
    if (t.value.trim()) t.form.requestSubmit();
  });
  doc.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-pad-edit]");
    if (!b) return;
    var f = doc.getElementById(b.getAttribute("data-pad-edit"));
    f.hidden = !f.hidden;
    b.setAttribute("aria-expanded", f.hidden ? "false" : "true");
    var t = $("textarea", f);
    if (!f.hidden) { t.focus(); t.setSelectionRange(t.value.length, t.value.length); }
    else t.value = t.defaultValue;
    /* it does not go out while it is being changed; closed again, its time starts anew */
    htmx.ajax("POST", "/dashboard/home-next/pad/note", { source: b, target: b, swap: "none", values: { id: $("[name=id]", f).value, "do": f.hidden ? "close" : "open" } });
  });
  /* any other press on the pad draws the list anew: an edit that is open stays, with what was typed. When its note went out
     meanwhile, the words go into the box above, so that nothing is lost */
  var edits = [];  /* a form with a field named "id" has that field as f.id */
  doc.addEventListener("htmx:beforeSwap", function (e) {
    var c = e.detail.requestConfig, t = e.detail.target;
    if (!t || t.id !== "pad-list" || !e.detail.shouldSwap) return;
    edits = all("form.h-padform:not([hidden])", t).filter(function (f) { return !(c && c.elt === f && e.detail.xhr.status < 400); })
      .map(function (f) { var x = $("textarea", f); return { id: f.getAttribute("id"), text: x.value, was: x.defaultValue, on: doc.activeElement === x }; });
  });
  doc.addEventListener("htmx:afterSettle", function () {  /* not afterSwap: settling writes the new `hidden` over it */
    if (!edits.length || !$("#pad-list")) return;
    var kept = edits; edits = [];
    kept.forEach(function (k) {
      var f = doc.getElementById(k.id), box = $("#pad-text");
      if (!f) { if (box && k.text !== k.was && !box.value) { box.value = k.text; box.focus(); } return; }
      var x = $("textarea", f), b = $('[data-pad-edit="' + k.id + '"]');
      f.hidden = false; x.value = k.text; if (b) b.setAttribute("aria-expanded", "true");
      if (k.on) x.focus({ preventScroll: true });
    });
  });

  toastClock();
  // a quiet fold low on the Home opens in sight, not under the edge of the screen (only on a press: a redraw scrolls nothing)
  document.addEventListener("click", function (e) {
    var head = e.target.closest && e.target.closest(".v3-quiet > details > summary");
    if (head) setTimeout(function () { if (head.parentNode.open) head.parentNode.scrollIntoView({ block: "nearest" }); }, 0);
  });
})();
