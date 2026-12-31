// A press that is answered with words: they are shown where the press was, on every page. Pages draw their note in many places
// (the top of a section, the top of a panel), so after the swap one that is out of sight is put beside the control again. After a
// refusal what was typed is put back and the cursor returns to the field.
(function () {
  "use strict";
  var doc = document, press = null;
  var NOTE = "[role=alert],[data-qa=board-said],[data-qa=ny-sent],.n-note[role=status]";
  var TYPED = "input:not([type]),input[type=text],input[type=search],input[type=url],input[type=number],input[type=date],textarea";

  function seen(el) {
    var r = el.getBoundingClientRect();
    return r.height > 0 && r.top >= 0 && r.bottom <= window.innerHeight;
  }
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
  function lists() { return doc.querySelectorAll(".n-scroll,.h-scroll"); }
  function nameOf(el, i) { return el.id || (el.parentElement && el.parentElement.id) + "|" + el.className + "|" + i; }
  doc.addEventListener("htmx:beforeSwap", function () {
    places = [];
    Array.prototype.forEach.call(lists(), function (el, i) { if (el.scrollTop) places.push([nameOf(el, i), el.scrollTop]); });
  });
  doc.addEventListener("htmx:afterSwap", function () {
    Array.prototype.forEach.call(lists(), function (el, i) {
      var was = places.filter(function (p) { return p[0] === nameOf(el, i); })[0];
      if (was) el.scrollTop = was[1];
    });
  });

  doc.addEventListener("htmx:beforeRequest", function (e) {
    var rc = e.detail.requestConfig, el = e.detail.elt;
    if (!rc || rc.verb === "get") return;
    var form = el.closest("form");
    var at = el.tagName === "FORM" ? (el.contains(doc.activeElement) ? doc.activeElement : el.querySelector("button")) || el : el;
    var values = {};
    if (form) Array.prototype.forEach.call(form.querySelectorAll(TYPED), function (f) { if (f.name) values[f.name] = f.value; });
    press = {
      xhr: e.detail.xhr, id: at.id, post: form && form.getAttribute("hx-post"), hidden: form ? hidden(form) : "", values: values,
      before: notes()  // the nodes: the same words said again are still new
    };
  });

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
        var field = bad && form && form.querySelector(TYPED + ",input[type=password]");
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
