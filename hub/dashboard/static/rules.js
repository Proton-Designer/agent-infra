/* The Rules scope bar: chips open menus (a button, so Enter and Space work), Escape or a click outside closes them, a team in
   the Teams menu shows its roles and members, and the Agents menu can be filtered. Delegated from the document: htmx replaces
   the whole editor after a change. */
(function () {
  "use strict";
  function chips() { return document.querySelectorAll(".r-chip[aria-controls]"); }
  function set(chip, open) {
    var menu = document.getElementById(chip.getAttribute("aria-controls"));
    chip.setAttribute("aria-expanded", open ? "true" : "false");
    if (menu) menu.hidden = !open;
  }
  function closeAll(keep) { Array.prototype.forEach.call(chips(), function (c) { if (c !== keep) set(c, false); }); }
  function showTeam(button) {
    var menu = button.closest(".r-menu");
    Array.prototype.forEach.call(menu.querySelectorAll(".r-teambtn"), function (b) {
      b.classList.toggle("on", b === button);
      b.setAttribute("aria-expanded", b === button ? "true" : "false");
    });
    Array.prototype.forEach.call(menu.querySelectorAll(".r-pane"), function (p) {
      p.hidden = p.getAttribute("data-pane") !== button.getAttribute("data-team");
    });
  }
  function filter(input) {
    var col = input.closest(".r-col"), want = input.value.trim().toLowerCase(), shown = 0;
    Array.prototype.forEach.call(col.querySelectorAll("a[data-layer]"), function (a) {
      var hit = (a.textContent + " " + a.getAttribute("data-layer").slice(6)).toLowerCase().indexOf(want) >= 0;
      a.hidden = !hit;
      if (hit) shown += 1;
    });
    col.querySelector(".r-none").hidden = shown > 0;
  }
  function closest(target, selector) { return target.closest ? target.closest(selector) : null; }
  document.addEventListener("click", function (e) {
    var chip = closest(e.target, ".r-chip[aria-controls]"), team = closest(e.target, ".r-teambtn");
    if (chip) {
      var open = chip.getAttribute("aria-expanded") !== "true";
      closeAll(chip);
      set(chip, open);
    } else if (team) {
      showTeam(team);
    } else if (!closest(e.target, ".r-menu")) {
      closeAll(null);
    }
  });
  document.addEventListener("mouseover", function (e) {
    var team = closest(e.target, ".r-teambtn");
    if (team) showTeam(team);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    var chip = document.querySelector('.r-chip[aria-expanded="true"]');
    if (!chip) return;
    e.preventDefault();
    set(chip, false);
    chip.focus();
  });
  document.addEventListener("input", function (e) {
    if (e.target.classList && e.target.classList.contains("r-filter")) filter(e.target);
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
  function open(p, yes) { p.list.hidden = !yes || !shown(p.list).length; p.search.setAttribute("aria-expanded", p.list.hidden ? "false" : "true"); }
  function hint(p) {
    var line = el("p", "muted r-hint", HINT); line.setAttribute("data-qa", "rule-value");
    p.value.replaceChildren(line);
  }
  function forget(p) { p.key.value = ""; p.custom.value = ""; p.submit.disabled = true; }
  function draw(p) {
    var typed = p.search.value.trim(), want = typed.toLowerCase();
    Array.prototype.forEach.call(p.list.querySelectorAll(".r-opt[data-key]"), function (o) {
      o.hidden = o.getAttribute("data-find").toLowerCase().indexOf(want) < 0;
    });
    p.own.hidden = !typed;
    p.own.querySelector("span").textContent = "Custom reminder: \u201c" + typed + "\u201d";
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
      if (p.list.hidden) { draw(p); return; }
      var next = e.key === "ArrowDown" ? at + 1 : at - 1;
      if (next < 0) p.search.focus(); else if (all[next]) all[next].focus();
    } else if (e.key === "Enter" && e.target === p.search && !p.list.hidden) {
      e.preventDefault();
      if (all.length) pick(all[0]);
    } else if (e.key === "Escape" && !p.list.hidden) {
      e.preventDefault(); p.search.focus(); p.list.hidden = true;
    }
  });
  document.addEventListener("toggle", function (e) {
    var box = e.target;
    if (!box.open || !box.matches || !box.matches(".r-add")) return;
    var first = box.querySelector(".r-searchbox:not([hidden]) input, .r-fallback:not([hidden]) input");
    if (first) first.focus();
  }, true);
})();
