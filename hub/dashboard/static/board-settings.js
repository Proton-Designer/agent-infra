/* Settings > Sources and sorting. The server draws the page again after every press (htmx); this keeps what the redraw would lose: the
   keyboard's place, open Manage panels, unsaved ticks. It opens the two dialogs, filters the chats as he types and says what Save would
   do. nav.js runs it again on every visit and takes the listeners away on leaving. Nothing typed as a password is kept anywhere. */
(function () {
  "use strict";
  var doc = document, open = {}, from = "", row = "", asked = false, kind = "g";
  function $(id) { return doc.getElementById(id); }
  function all(sel, el) { return Array.prototype.slice.call((el || doc).querySelectorAll(sel)); }
  function up(e, sel) { return e.target && e.target.closest ? e.target.closest(sel) : null; }
  function root() { return $("board-root"); }
  if (!root()) return;
  var coarse = window.matchMedia("(pointer: coarse)").matches;

  // ---------------------------------------------------------------- the keyboard's place
  function back() {
    var el = from && $(from), at = row && $(row);
    if (!el || el.disabled || !el.getClientRects().length) el = at && all("button, select, input", at).filter(function (x) { return x.type !== "hidden" && !x.disabled && x.getClientRects().length; })[0];
    if (el) el.focus({ preventScroll: true });
  }
  function show(id) { var d = $(id); if (d && !d.open) { d.showModal(); } return d; }
  function say(el, text, link) {
    var p = doc.createElement("p"); p.className = "rules-note bad"; p.setAttribute("role", "alert"); p.setAttribute("data-local", ""); p.textContent = text;
    if (link) { var a = doc.createElement("a"); a.href = "/dashboard/login"; a.textContent = " Sign in"; p.appendChild(a); }
    el.insertBefore(p, el.firstChild);
  }

  // ---------------------------------------------------------------- Choose chats
  function boxes() { return all("#chats-list input[type=checkbox]"); }
  function plain(s) { return s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase(); }
  function words(label) { return label._words || (label._words = plain(label.getAttribute("data-name"))); }
  function hits(label, q, digits) { var w = words(label); return w.indexOf(q) >= 0 || (digits.length > 2 && w.replace(/[^\d]/g, "").indexOf(digits) >= 0); }
  function filter() {
    var list = $("chats-list"), find = $("chat-search"); if (!list || !find) return;
    var typed = find.value.trim(), q = plain(typed), digits = /^[\d\s()+.-]+$/.test(typed) ? typed.replace(/\D/g, "") : "", n = 0;
    all("section", list).forEach(function (part) {
      var here = 0, mine = q || kind === "on" || part.getAttribute("data-part") === kind;
      all(".set-chat", part).forEach(function (l) {
        var on = mine && (q ? hits(l, q, digits) : kind !== "on" || l.querySelector("input[type=checkbox]").checked);
        l.hidden = !on; if (on) here++;
      });
      var older = part.querySelector(".chats-older"); if (older) older.hidden = kind === "on" && !q;
      part.hidden = !here && !(mine && older && !older.hidden); n += here;
    });
    list.classList.toggle("both", !!q || kind === "on");
    all(".chats-top [data-kind]").forEach(function (b) { b.setAttribute("aria-pressed", !q && b.getAttribute("data-kind") === kind ? "true" : "false"); });
    var none = $("chats-none"); none.hidden = n > 0;
    none.textContent = n ? "" : q ? "No chat goes by “" + typed + "”." : kind === "on" ? "No chat is chosen yet." : "None.";
  }
  function changes() {
    var add = 0, off = 0, key = false, on = 0;
    boxes().forEach(function (b) {
      var was = b.hasAttribute("data-was");
      if (b.checked) on++;
      if (b.checked && !was) add++; else if (!b.checked && was) off++;
      if (b.checked && (!was || b.hasAttribute("data-waits"))) key = true;
      // the server needs only the chats that are, or were, ticked
      var shown = b.previousElementSibling; if (shown) shown.disabled = !(was || b.checked);
    });
    all("#chats-save [data-carried]").forEach(function (c) { if (c.getAttribute("data-carried") === "on") { on++; add++; key = true; } else off++; });
    return { add: add, off: off, key: key, on: on };
  }
  function dirty() { if (!$("chats-save")) return false; var c = changes(); return c.add + c.off > 0; }
  function tally() {
    var form = $("chats-save"); if (!form) return;
    var c = changes(), said = [], pw = $("chats-pw");
    if (c.add) said.push(c.add + " to add"); if (c.off) said.push(c.off + " to remove");
    $("chats-sum").textContent = c.on + " chosen" + (said.length ? " · " + said.join(", ") : "");
    $("chats-n").textContent = c.on;
    pw.hidden = !(c.key || pw.hasAttribute("data-refused"));
    $("chats-go").disabled = !said.length && !form.hasAttribute("data-sync");
    var kept = {}; if (said.length) boxes().forEach(function (b) { if (b.checked !== b.hasAttribute("data-was")) kept[b.value] = b.checked; });
    window.__chatTicks = said.length ? kept : null;  // in memory only: he may leave the page and come back
  }
  function filled() {  // the list arrived
    var kept = window.__chatTicks;
    if (kept && $("chats-list")) {
      var n = 0; boxes().forEach(function (b) { if (b.value in kept && b.checked !== kept[b.value]) { b.checked = kept[b.value]; n++; } });
      if (n) all(".chats-back").forEach(function (p) { p.hidden = false; });
    }
    asked = false; tally(); if (!$("chats-list")) return;
    // his chosen ones are what he sees first, also when they are all one-to-one
    if (!doc.querySelector("#chats-list [data-kind=g] :checked") && doc.querySelector("#chats-list [data-kind=o] :checked")) kind = "o";
    filter();
    var find = $("chat-search"), d = $("chats-dlg");
    if (d.open && (!doc.activeElement || !d.contains(doc.activeElement) || doc.activeElement === d || doc.activeElement.id === "s-chats" || doc.activeElement.hasAttribute("data-close"))) (find && !coarse ? find : $("s-chats")).focus({ preventScroll: true });
  }
  function leave(ask) {  // Keep choosing, or not?
    var block = $("chats-leave"); if (!block) return;
    asked = ask; block.hidden = !ask; $("chats-do").hidden = ask;
    if (ask) $("chats-stay").focus(); else ($("chat-search") && !coarse ? $("chat-search") : $("s-chats")).focus({ preventScroll: true });
  }
  function shut(d) {
    if (d.id === "chats-dlg") {
      if (d.querySelector("#chats-save.htmx-request")) return;  // Save is on its way: its answer is said here
      if (dirty()) return leave(true);
      d.close(); $("chats-in").textContent = ""; from = "choose-chats"; row = "src-imessage";
    } else d.close();
    back();
  }
  function loading() {
    var box = $("chats-in"), p = doc.createElement("p"); box.textContent = "";
    p.className = "chats-wait"; p.setAttribute("role", "status"); p.textContent = "Looking up your chats…"; box.appendChild(p);
    kind = "g"; show("chats-dlg"); $("s-chats").focus();
  }

  // ---------------------------------------------------------------- presses
  doc.addEventListener("click", function (e) {
    if (!up(e, "#board-root")) return;
    var b;
    if (e.target.tagName === "DIALOG") { var r = e.target.getBoundingClientRect(); if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) shut(e.target); return; }
    if (up(e, "#choose-chats")) return loading();
    if (up(e, "[data-again]")) { $("choose-chats").click(); return; }
    if ((b = up(e, "[data-close]"))) {
      var d = b.closest("dialog"), note = b.closest(".set-note");
      if (d) shut(d); else if (note) { var at = note.closest(".set-row"); note.remove(); from = ""; row = at.id; back(); }
    } else if ((b = up(e, "[data-more]"))) {
      var id = b.getAttribute("data-more"), panel = $(id); panel.hidden = !panel.hidden; open[id] = !panel.hidden;
      b.setAttribute("aria-expanded", String(open[id]));
    } else if ((b = up(e, "[data-goto]"))) {
      var to = $(b.getAttribute("data-goto")); to.scrollIntoView({ block: "center", behavior: "smooth" }); from = ""; row = to.id; back();
    } else if ((b = up(e, ".chats-top [data-kind]"))) {
      kind = b.getAttribute("data-kind"); $("chat-search").value = ""; filter(); $("chats-list").scrollTop = 0;
    } else if (up(e, "#chats-stay")) leave(false);
    else if (up(e, "#chats-drop")) { window.__chatTicks = null; $("chats-in").textContent = ""; asked = false; shut($("chats-dlg")); }
    else if ((b = up(e, "#chats-eye"))) {
      var pw = $("chats-password"), see = pw.type === "password"; pw.type = see ? "text" : "password";
      b.setAttribute("aria-pressed", String(see)); b.setAttribute("aria-label", see ? "Hide the password" : "Show the password"); b.textContent = see ? "Hide" : "Show"; pw.focus();
    }
  });
  doc.addEventListener("change", function (e) { if (up(e, "#chats-list")) tally(); });
  doc.addEventListener("input", function (e) {
    var t = e.target;
    if (t.id === "chat-search") { filter(); $("chats-list").scrollTop = 0; }
    if (t.id === "keep-days") { $("keep-save").hidden = t.value === t.getAttribute("data-now"); $("keep-less").hidden = !(t.value && +t.value < +t.getAttribute("data-now")); }
    if (t.id === "pw-new" || t.id === "pw-again") $("pw-again").setCustomValidity($("pw-again").value && $("pw-again").value !== $("pw-new").value ? "The two new passwords are not the same." : "");
    if (t.getAttribute && t.getAttribute("aria-invalid")) t.removeAttribute("aria-invalid");
  });
  doc.addEventListener("keydown", function (e) {
    var t = e.target, d = doc.querySelector("#board-root dialog[open]");
    if (t.id === "chats-password" && e.getModifierState) $("chats-caps").hidden = !e.getModifierState("CapsLock");
    if (!d || e.isComposing) return;
    if (e.key === "Escape") {
      e.preventDefault();
      if (t.id === "chat-search" && t.value) { t.value = ""; filter(); } else if (asked) leave(false); else shut(d);
    } else if (d.id === "chats-dlg" && (e.key === "ArrowDown" || e.key === "ArrowUp" || (e.key === "Enter" && t.id === "chat-search"))) {
      var find = $("chat-search"); if (!find || (t !== find && t.type !== "checkbox")) return;
      if (e.key === "Enter" && find.form.hasAttribute("data-older")) return;  // the server looks among the older ones too
      e.preventDefault();
      var list = boxes().filter(function (b) { return !b.closest("[hidden]"); }), i = list.indexOf(t) + (e.key === "ArrowUp" ? -1 : 1);
      if (t === find && e.key === "ArrowUp") return;
      var to = i < 0 ? find : list[i]; if (to) { to.focus({ preventScroll: true }); if (to !== find) to.closest(".set-chat").scrollIntoView({ block: "nearest" }); }
    }
  });
  doc.addEventListener("cancel", function (e) { if (up(e, "#board-root")) { e.preventDefault(); shut(e.target); } }, true);
  window.addEventListener("beforeunload", function (e) { if (dirty()) e.preventDefault(); });
  if (window.visualViewport && !window.__setFit) {  // once: nav.js does not take this listener away on leaving
    window.__setFit = true;  // the keyboard of a phone covers the foot of a dialog that is as high as the screen
    var fit = function () { doc.documentElement.style.setProperty("--set-vh", window.visualViewport.height + "px"); };
    window.visualViewport.addEventListener("resize", fit); fit();
  }

  // ---------------------------------------------------------------- around a redraw
  function ours(e) { return e.detail && e.detail.elt && e.detail.elt.closest && e.detail.elt.closest("#board-root"); }
  doc.addEventListener("htmx:beforeRequest", function (e) {
    var f = e.detail.elt; if (!ours(e)) return;
    if (f.hasAttribute("data-poll")) {  // never draws the page again under his hands
      if (doc.querySelector("#board-root dialog[open]") || all("#board-root input:not([type=hidden]):not([type=checkbox])").some(function (i) { return i.value !== i.defaultValue; })) e.preventDefault();
      return;
    }
    if (f.id === "chats-save") {
      var pw = $("chats-password");
      if (!pw.closest("[hidden]") && !pw.value) { e.preventDefault(); pw.setAttribute("aria-invalid", "true"); pw.focus(); return; }
      pw.type = "password"; all("#chats-foot .rules-note").forEach(function (p) { p.remove(); });
    }
    all("[data-local]", f.closest(".set-row, dialog") || f).forEach(function (p) { p.remove(); });
    if (!f.closest("dialog")) {
      var at = f.closest(".set-row"), b = f.querySelector("button[type=submit], select"); row = at ? at.id : ""; from = b ? b.id : "";
      if (from.indexOf("off-") === 0) open["manage-" + from.slice(4)] = false;  // what comes next is asked in the row
    }
  });
  doc.addEventListener("htmx:afterSettle", function (e) {
    if (!root()) return;
    var el = e.detail.elt || e.target, whole = el.id === "board-root", focus;
    Object.keys(open).forEach(function (id) { var p = $(id), b = doc.querySelector('[data-more="' + id + '"]'); if (p && b) { p.hidden = !open[id]; b.setAttribute("aria-expanded", String(open[id])); } });
    if (el.id === "chats-in") filled();
    if (el.id === "chats-foot") tally();
    if (el.id === "chats-foot" || el.id === "chats-in") { focus = el.querySelector("[data-focus]"); if (focus) focus.focus(); return; }
    if (!whole) return;
    var d = doc.querySelector("#board-root dialog[data-open]");
    if (d) { show(d.id); focus = d.querySelector("[data-focus]"); if (focus) focus.focus(); return; }
    if (e.detail.requestConfig && e.detail.requestConfig.elt && e.detail.requestConfig.elt.hasAttribute("data-poll")) return;
    focus = doc.querySelector("#board-root [data-focus]"); if (focus) focus.focus({ preventScroll: true }); else back();
    var note = doc.querySelector("#board-root .set-note"); if (note) note.scrollIntoView({ block: "nearest" });
  });
  doc.addEventListener("htmx:afterSwap", function (e) {  // the foot came back with the saved number: his own, before it is painted
    var f = e.detail.requestConfig && e.detail.requestConfig.elt; if (f && f.id === "chats-save") tally();
  });
  doc.addEventListener("htmx:beforeSwap", function (e) {  // Save went through: nothing is unsaved any more
    var f = e.detail.requestConfig && e.detail.requestConfig.elt; if (f && f.id === "chats-save" && e.detail.xhr.status === 200 && !e.detail.xhr.getResponseHeader("HX-Retarget")) window.__chatTicks = null;
  });
  function failed(e) {
    if (!ours(e) || e.detail.elt.hasAttribute("data-poll")) return;
    var f = e.detail.elt, code = e.detail.xhr ? e.detail.xhr.status : 0, out = code === 401 || code === 403;
    var text = out ? "You are signed out. Nothing was changed." : code ? "That did not work (" + code + "). Try again." : "The hub did not answer. Look whether it was done before you try again.";
    if (f.contains($("choose-chats"))) {
      var box = $("chats-in"), p = doc.createElement("p"), b = doc.createElement("button"); box.textContent = "";
      p.className = "chats-wait bad"; p.setAttribute("role", "alert"); p.textContent = out ? "You are signed out." : "Your chats could not be looked up."; b.type = "button"; b.textContent = "Try again"; b.setAttribute("data-again", "");
      box.appendChild(p); if (!out) { p.appendChild(doc.createElement("br")); p.appendChild(b); b.focus(); } else say(box, text, true);
      return;
    }
    if (f.id === "chats-save") return say($("chats-do"), text, out);
    if (f.closest("dialog")) return say(f.closest("dialog").querySelector(".set-ask, .chats-top"), text, out);
    var at = f.closest(".set-row"); if (!at) return;
    var note = doc.createElement("div"); note.className = "set-note"; note.setAttribute("data-local", ""); say(note, text, out); at.appendChild(note); back();
  }
  ["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach(function (n) { doc.addEventListener(n, failed); });
})();
