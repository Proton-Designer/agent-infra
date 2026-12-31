/* The Rules screen (RULES-B). On a phone the list on the left becomes a select: choosing an item opens it at once (the Show
   button stays for a page without this file). */
(function () {
  "use strict";
  function hideGo() {
    Array.prototype.forEach.call(document.querySelectorAll(".r-jump .r-go"), function (b) { b.hidden = true; });
  }
  hideGo();
  document.addEventListener("htmx:load", hideGo);
  document.addEventListener("change", function (e) {
    var sel = e.target.closest && e.target.closest(".r-jump select");
    if (sel) sel.form.submit();
  });
})();

/* The add-rule composer (RULES-UI-A). Without this file the datalist input still adds a catalog rule; with it, one search box
   offers the rules (title and description) and, for anything else, a custom reminder. Delegated: htmx replaces the editor. */
(function () {
  "use strict";
  var HINT = "Pick a rule to set its value. Typing anything else offers a custom reminder.";
  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text) n.textContent = text; return n; }
  function parts(node) {
    var form = node.closest("form");
    return { form: form, search: form.querySelector(".r-search"), list: form.querySelector(".r-combo-list"), key: form.querySelector(".r-key"),
             custom: form.querySelector(".r-custom"), value: form.querySelector(".r-value"), submit: form.querySelector(".r-submit"),
             own: form.querySelector(".r-opt-custom") };
  }
  function shown(list) { return Array.prototype.filter.call(list.querySelectorAll(".r-opt"), function (o) { return !o.hidden; }); }
  // RULES-PICKER-KEYS: the option that was picked, so the keyboard keeps it and never swaps it for the first one
  function chosen(p) {
    if (p.custom.value) return p.own;
    return p.key.value ? p.list.querySelector('.r-opt[data-key="' + p.key.value + '"]') : null;
  }
  function mark(p) {
    var kept = chosen(p);
    Array.prototype.forEach.call(p.list.querySelectorAll(".r-opt"), function (o) {
      if (o === kept) o.setAttribute("aria-current", "true"); else o.removeAttribute("aria-current");
    });
  }
  function open(p, yes) {
    p.list.hidden = !yes || !shown(p.list).length; p.search.setAttribute("aria-expanded", p.list.hidden ? "false" : "true");
    if (!p.list.hidden) p.list.scrollIntoView({ block: "nearest" });
  }
  function hint(p) {
    var line = el("p", "muted r-hint", HINT); line.setAttribute("data-qa", "rule-value");
    p.value.replaceChildren(line);
  }
  function forget(p) { p.key.value = ""; p.custom.value = ""; p.submit.disabled = true; }
  function draw(p) {
    var typed = p.key.value ? "" : p.search.value.trim(), want = typed.toLowerCase();  // a picked rule: list them all again
    Array.prototype.forEach.call(p.list.querySelectorAll(".r-opt[data-key]"), function (o) {
      o.hidden = o.getAttribute("data-find").toLowerCase().indexOf(want) < 0;
    });
    p.own.hidden = !typed;
    p.own.querySelector("span").textContent = "Custom reminder: \u201c" + typed + "\u201d";
    mark(p);
    open(p, true);
  }
  function pick(option) {
    var p = parts(option);
    if (option.hasAttribute("data-key")) {
      p.key.value = option.getAttribute("data-key"); p.custom.value = ""; p.search.value = option.getAttribute("data-title");
      window.htmx.ajax("GET", "/dashboard/rules-do/value-field?rule_key=" + encodeURIComponent(p.key.value), { target: p.value, swap: "innerHTML" });
    } else {
      var typed = p.search.value.trim(), label = el("label", "r-wide", "What the agent is told"), text = el("textarea");
      p.key.value = ""; p.custom.value = typed.slice(0, 40);
      text.name = "value"; text.required = true; text.maxLength = 500; text.rows = 2; text.value = typed; text.setAttribute("data-qa", "rule-value");
      label.appendChild(text);
      p.value.replaceChildren(label, el("p", "muted r-hint", "A reminder named \u201c" + p.custom.value + "\u201d. Agents are told it; nothing enforces it."));
    }
    p.submit.disabled = false;
    open(p, false);
    p.search.focus();
    p.list.hidden = true;
  }
  function enhance(root) {
    Array.prototype.forEach.call((root.querySelectorAll ? root : document).querySelectorAll(".r-composer .r-fallback"), function (old) {
      var form = old.closest("form");
      if (!window.htmx || form.getAttribute("data-enhanced")) return;
      form.setAttribute("data-enhanced", "1");
      old.hidden = true; old.querySelector("input").disabled = true;
      form.querySelector(".r-searchbox").hidden = false;
      form.querySelector(".r-key").disabled = false;
      form.querySelector(".r-submit").disabled = true;
    });
  }
  document.addEventListener("htmx:load", function (e) { enhance(e.target); });
  enhance(document);
  document.addEventListener("focusin", function (e) {
    if (e.target.classList.contains("r-search")) { var p = parts(e.target); if (!p.key.value && !p.custom.value) draw(p); return; }
    Array.prototype.forEach.call(document.querySelectorAll(".r-combo-list:not([hidden])"), function (list) {
      if (!list.closest(".r-combo").contains(e.target)) list.hidden = true;
    });
  });
  document.addEventListener("input", function (e) {
    if (!e.target.classList.contains("r-search")) return;
    var p = parts(e.target);
    if (p.key.value || p.custom.value) hint(p);
    forget(p); draw(p);
  });
  document.addEventListener("click", function (e) {
    var option = e.target.closest && e.target.closest(".r-opt");
    if (option) { pick(option); return; }
    if (e.target.classList && e.target.classList.contains("r-search")) { draw(parts(e.target)); return; }
    var cancel = e.target.closest && e.target.closest("[data-r-cancel]");
    if (cancel) {
      var form = cancel.closest("form"), box = cancel.closest("details");
      form.reset();
      if (form.getAttribute("data-enhanced")) { var p = parts(cancel); forget(p); hint(p); p.list.hidden = true; }
      box.open = false;
      box.querySelector("summary").focus();
      return;
    }
    Array.prototype.forEach.call(document.querySelectorAll(".r-combo-list:not([hidden])"), function (list) {
      if (!list.closest(".r-combo").contains(e.target)) list.hidden = true;
    });
  });
  document.addEventListener("keydown", function (e) {
    var combo = e.target.closest && e.target.closest(".r-combo");
    if (!combo || !combo.closest("form").getAttribute("data-enhanced")) return;
    var p = parts(e.target), all = shown(p.list), at = all.indexOf(e.target);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      var kept = chosen(p);
      if (p.list.hidden) { draw(p); if (kept) kept.focus(); return; }
      if (at < 0 && kept && e.key === "ArrowDown") { kept.focus(); return; }
      var next = e.key === "ArrowDown" ? at + 1 : at - 1;
      if (next < 0) p.search.focus(); else if (all[next]) all[next].focus();
    } else if (e.key === "Enter" && e.target === p.search && !p.list.hidden) {
      e.preventDefault();
      if (chosen(p)) p.list.hidden = true;  // already picked: close, keeping its value as edited
      else if (all.length) pick(all[0]);
    } else if (e.key === "Escape" && !p.list.hidden) {
      e.preventDefault(); p.search.focus(); p.list.hidden = true;
    }
  });
  document.addEventListener("toggle", function (e) {
    var box = e.target;
    if (!box.open || !box.matches || !box.matches(".r-add")) return;
    var first = box.querySelector(".r-searchbox:not([hidden]) input, .r-fallback:not([hidden]) input, [name=custom_name][type=text]");
    if (first) first.focus();
  }, true);
})();

/* A question of this screen is a dialog: opened when the page brought one, closed by Escape, beside it and Cancel (nothing was
   written yet). The keyboard goes back to what was pressed. */
(function () {
  "use strict";
  var from = "", doc = document;
  function key(el) {  // a name for what was pressed that also holds after the redraw
    var f = el && el.closest("form, a, summary"), r = el && el.closest("[data-rule], [data-schedule]");
    return f ? [r ? r.getAttribute("data-rule") || r.getAttribute("data-schedule") : "", f.getAttribute("hx-post") || f.className] : "";
  }
  function back() {
    if (!from) return;
    var want = from.join("|"), all = doc.querySelectorAll("#rules-root form[hx-post] button[type=submit], #rules-root summary");
    var same = Array.prototype.filter.call(all, function (b) { return !b.closest("dialog") && key(b) && key(b).join("|") === want; });
    var el = same.filter(function (b) { return b.getClientRects().length; })[0] || same[0]; if (!el) return;
    for (var box = el.parentElement.closest("details"); box; box = box.parentElement.closest("details")) box.open = true;  // the redraw closed it
    el.focus({ preventScroll: true });
  }
  function show() {
    var d = doc.querySelector("#rules-root dialog[data-open]"); if (!d || d.open) return;
    d.showModal(); (d.querySelector("button.primary") || d.querySelector("[data-close]")).focus();  // what deletes or switches off starts on Cancel
  }
  function shut(d) { d.close(); d.removeAttribute("data-open"); back(); }
  show();
  doc.addEventListener("htmx:beforeRequest", function (e) { var f = e.detail.elt; if (f.closest && f.closest("#rules-root") && !f.closest("dialog")) from = key(f.querySelector("button[type=submit]") || f); });
  doc.addEventListener("htmx:afterSettle", function () {
    if (doc.querySelector("#rules-root dialog[data-open]")) return show();
    if (from && (!doc.activeElement || doc.activeElement === doc.body)) back();
  });
  doc.addEventListener("click", function (e) {
    var d = e.target.closest && e.target.closest("#rules-root dialog"); if (!d) return;
    if (e.target.closest("[data-close]")) { e.preventDefault(); e.stopPropagation(); return shut(d); }
    if (e.target === d) { var r = d.getBoundingClientRect(); if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) shut(d); }
  }, true);
  doc.addEventListener("cancel", function (e) { if (e.target.closest && e.target.closest("#rules-root")) { e.preventDefault(); shut(e.target); } }, true);
})();
