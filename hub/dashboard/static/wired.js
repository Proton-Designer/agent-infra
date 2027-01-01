/* PRESS-BEFORE-WIRED: htmx wires new content a moment after it is on the screen (about 20 ms after a redraw; on first load, once
   every script has arrived). A press in that gap fell to the browser: a form was sent by itself as a plain GET of this page, which
   reloaded it and lost the question just asked, and put what was typed in the address. Such a press is held here and made again
   once htmx has wired the thing. Loaded in the head, before everything it protects. */
(function () {
  "use strict";
  var HX = "[hx-get],[hx-post],[hx-put],[hx-patch],[hx-delete]", EVERY_MS = 20, TRIES = 500, held = new WeakSet();
  function wired(el) { var d = el["htmx-internal-data"]; return !!(d && d.initHash !== undefined && d.initHash !== null); }
  function later(el, again) {
    if (held.has(el)) return;  // pressed twice while waiting: one press is made
    held.add(el);
    var left = TRIES;
    (function look() {
      if (!held.has(el)) return;  // a later press went through by itself: this one is not made again
      if (!el.isConnected || !left--) { held.delete(el); return; }
      if (!wired(el)) { setTimeout(look, EVERY_MS); return; }
      held.delete(el);
      again();
    })();
  }
  // on the document, so htmx's own listener on the form has had its say first
  document.addEventListener("submit", function (e) {
    var form = e.target, by = e.submitter, el = by && by.matches(HX) ? by : form;
    if (!el.matches || !el.matches(HX)) return;
    if (wired(el)) held.delete(el);
    if (e.defaultPrevented) return;
    e.preventDefault();  // never the browser's own GET of a form that is htmx's to send
    if (!wired(el)) later(el, function () {
      if (el !== form) el.click();
      else if (!by) form.requestSubmit();
      else if (by.form === form) form.requestSubmit(by);  // its button gone: dropped, not sent without its name and value
    });
  });
  // a button outside a form does nothing by itself: without this its press is simply lost
  document.addEventListener("click", function (e) {
    var el = e.target && e.target.closest && e.target.closest("button");
    if (!el || el.form || !el.matches(HX)) return;
    if (wired(el)) { held.delete(el); return; }
    if (e.defaultPrevented) return;
    later(el, function () { el.click(); });
  });
})();
