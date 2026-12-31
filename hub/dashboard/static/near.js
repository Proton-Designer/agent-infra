// A press that is answered with words: they are shown where the press was, on every page. Pages draw their note in many places
// (the top of a section, the top of a panel), so after the swap one that is out of sight is put beside the control again. After a
// refusal what was typed is put back and the cursor returns to the field. A page that places its own words and focus says
// `data-own-notes` on its root: nothing is moved, filled or focused there.
(function () {
  "use strict";
  var doc = document, press = null;
  var NOTE = "[role=alert],[data-qa=board-said],[data-qa=ny-sent],.n-note[role=status]";
  var TYPED = "input:not([type]),input[type=text],input[type=search],input[type=url],input[type=number],input[type=date],textarea";

  function seen(el) {
    var r = el.getBoundingClientRect();
    return r.height > 0 && r.top >= 0 && r.bottom <= window.innerHeight;
  }
  function own(el) { return !!(el && el.closest && el.closest("[data-own-notes]")); }
  // nothing lies over it (a phone's bottom bar covers the foot of the screen)
  function clear(el) {
    var r = el.getBoundingClientRect(), hit = doc.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return !!hit && (el === hit || el.contains(hit));
  }
  function notes() {
    return Array.prototype.filter.call(doc.querySelectorAll(NOTE), function (n) {
      return n.textContent.trim() && n.getClientRects().length && getComputedStyle(n).position !== "fixed";
    });
  }
  function hidden(form) {
    return Array.prototype.map.call(form.querySelectorAll("input[type=hidden]"), function (i) { return i.name + "=" + i.value; }).join("&");
  }
  // the same control in what was drawn anew: by its id, else by what its form sends
  function again(p) {
    if (p.id) return doc.getElementById(p.id);
    var forms = doc.querySelectorAll("form[hx-post]");
    for (var i = 0; i < forms.length; i++) {
      if (forms[i].getAttribute("hx-post") === p.post && hidden(forms[i]) === p.hidden) {
        return forms[i].querySelector("button:not([type=button])") || forms[i];
      }
    }
    return null;
  }

  // a redraw (the 30 s refresh too) leaves every capped list where it was scrolled to
  var places = [];
  function lists() {
    return Array.prototype.filter.call(doc.querySelectorAll(".n-scroll,.h-scroll"), function (el) { return !own(el); });
  }
  function nameOf(el, i) { return el.id || (el.parentElement && el.parentElement.id) + "|" + el.className + "|" + i; }
  doc.addEventListener("htmx:beforeSwap", function () {
    places = [];
    lists().forEach(function (el, i) { if (el.scrollTop) places.push([nameOf(el, i), el.scrollTop]); });
  });
  doc.addEventListener("htmx:afterSwap", function () {
    lists().forEach(function (el, i) {
      var was = places.filter(function (p) { return p[0] === nameOf(el, i); })[0];
      if (was) el.scrollTop = was[1];
    });
  });

  doc.addEventListener("htmx:beforeRequest", function (e) {
    var rc = e.detail.requestConfig, el = e.detail.elt;
    if (!rc || rc.verb === "get" || own(el) || own(e.detail.target)) return;
    Array.prototype.forEach.call(doc.querySelectorAll("[data-near]"), function (n) { n.remove(); });
    var form = el.closest("form");
    var at = el.tagName === "FORM" ? (el.contains(doc.activeElement) ? doc.activeElement : el.querySelector("button")) || el : el;
    var values = {};
    if (form) Array.prototype.forEach.call(form.querySelectorAll(TYPED), function (f) { if (f.name) values[f.name] = f.value; });
    var on = doc.activeElement;
    press = {
      field: on && form && form.contains(on) && on.matches(TYPED + ",input[type=password]") ? on.name : "",
      xhr: e.detail.xhr, id: at.id, post: form && form.getAttribute("hx-post"), hidden: form ? hidden(form) : "", values: values,
      before: notes()  // the nodes: the same words said again are still new
    };
  });

  // htmx draws no refusal (4xx, 5xx, no answer). Where the page says nothing of its own, it is said at the press.
  function why(x) {
    if (!x || !x.status) return "The hub did not answer. Try again.";
    var said = new DOMParser().parseFromString(x.responseText || "", "text/html").querySelector("[role=alert]");
    if (said) return said.textContent.trim();
    try { var d = JSON.parse(x.responseText).detail; if (typeof d.message === "string") return d.message; } catch (ignore) { /* not ours */ }
    return "That did not work (" + x.status + ").";
  }
  function refused(e) {
    var p = press;
    if (!p || e.detail.xhr !== p.xhr || (e.detail.target && e.detail.target.id === "msgs")) return;  // teams.js says that one
    press = null;
    setTimeout(function () {
      var control = again(p);
      if (!control || notes().some(function (n) { return p.before.indexOf(n) < 0; })) return;
      var note = doc.createElement("p"), by = control.closest("form") || control;
      note.className = "err"; note.setAttribute("role", "alert"); note.setAttribute("data-near", "");
      note.textContent = why(e.detail.xhr);
      by.parentNode.insertBefore(note, by);
      if (!seen(note)) note.scrollIntoView({ block: "center" });
      var field = p.field && by.querySelector("[name='" + p.field + "']");
      if (field) field.focus({ preventScroll: true });
    }, 0);
  }
  doc.addEventListener("htmx:responseError", refused);
  doc.addEventListener("htmx:sendError", refused);

  doc.addEventListener("htmx:afterSettle", function (e) {
    var p = press;
    if (!p || e.detail.xhr !== p.xhr) return;
    press = null;
    setTimeout(function () {  // after the screen's own scripts have set the focus
      var said = notes().filter(function (n) { return p.before.indexOf(n) < 0; })[0];
      var control = said && again(p);
      if (!said) return;
      var bad = said.getAttribute("role") === "alert" || said.classList.contains("bad");
      var form = control && control.closest("form");
      if (bad && form) Array.prototype.forEach.call(form.querySelectorAll(TYPED), function (f) {
        if (f.name && p.values[f.name] && !f.value) f.value = p.values[f.name];
      });
      if (control) {
        // back where the cursor was, else the first box to type in
        var field = bad && form && ((p.field && form.querySelector("[name='" + p.field + "']")) || form.querySelector(TYPED + ",input[type=password]"));
        if (!clear(field || control)) (field || control).scrollIntoView({ block: "center" });
        var near = Math.abs(said.getBoundingClientRect().bottom - control.getBoundingClientRect().top) < 160;
        if (!seen(said) || !near) {
          var by = form || control;
          by.parentNode.insertBefore(said, by);
        }
        if (field) field.focus({ preventScroll: true });
      } else {
        said.scrollIntoView({ block: "center" });
      }
    }, 0);
  });
})();
