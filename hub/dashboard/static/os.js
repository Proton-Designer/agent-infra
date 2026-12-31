// Agent OS console behaviour (TASK-104): theme toggle, "More" sheet, command palette (Cmd/Ctrl-K), live chat / activity feed.
// No inline script (CSP default-src 'self'); message text is untrusted and only ever written with textContent.
(function () {
  "use strict";
  var doc = document, root = doc.documentElement;
  function $(s, c) { return (c || doc).querySelector(s); }
  function $$(s, c) { return Array.prototype.slice.call((c || doc).querySelectorAll(s)); }

  // ---- theme ----
  function currentTheme() {
    var t = root.getAttribute("data-theme");
    if (t) return t;
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }
  function setTheme(t) {
    root.setAttribute("data-theme", t);
    try { localStorage.setItem("os-theme", t); } catch (e) {}
    var m = $("meta[name=theme-color]");
    if (m) m.setAttribute("content", t === "light" ? "#f5f6fa" : "#0b0d12");
  }
  function toggleTheme() { setTheme(currentTheme() === "light" ? "dark" : "light"); }

  // ---- sheet ----
  function sheet(open) { doc.body.classList.toggle("sheet-open", !!open); }

  // ---- toast ----
  function toast(text) {
    var t = doc.createElement("div");
    t.className = "toast"; t.setAttribute("role", "status"); t.textContent = text;
    doc.body.appendChild(t);
    setTimeout(function () { t.remove(); }, 2400);
  }

  // ---- command palette ----
  var palette = null, items = [], shown = [], sel = 0, loaded = false;
  var PAGES = [
    ["Overview", "/dashboard", "page"], ["Chat", "/dashboard/channels", "page"], ["Agents", "/dashboard/agents", "page"],
    ["Work", "/dashboard/work", "page"], ["Brain", "/dashboard/brain", "page"], ["Security & connections", "/dashboard/security", "page"],
    ["Setup", "/dashboard/setup", "page"]
  ];
  function loadPalette() {
    if (loaded) return;
    loaded = true;
    var six = $(".nav[data-six]");  // the menu of six is the list of pages
    var pages = six ? $$("a", six).map(function (a) { return [a.querySelector("span").textContent, a.getAttribute("href"), "page"]; }) : PAGES;
    items = pages.map(function (p) { return { label: p[0], href: p[1], kind: p[2] }; });
    items.push({ label: "Toggle light / dark", kind: "action", run: toggleTheme });
    fetch("/dashboard/palette.json", { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
      if (!d) return;
      (d.agents || []).forEach(function (a) {
        items.push({ label: "Agent " + a.id, href: "/dashboard/agents", kind: "agent" });
        items.push({ label: "DM " + a.id, href: "/dashboard/dm/" + encodeURIComponent(a.id), kind: "dm" });
      });
      (d.rooms || []).forEach(function (r) { items.push({ label: "Room " + r.label, href: "/dashboard/channels/" + encodeURIComponent(r.id), kind: "room" }); });
      render();
    }).catch(function () {});
  }
  function score(label, q) {
    label = label.toLowerCase(); if (!q) return 1;
    var i = label.indexOf(q); if (i >= 0) return 100 - i;
    var j = 0; for (var k = 0; k < label.length && j < q.length; k++) if (label[k] === q[j]) j++;
    return j === q.length ? 10 : 0;
  }
  function render() {
    if (!palette) return;
    var q = $("input", palette).value.trim().toLowerCase();
    shown = items.map(function (it) { return { it: it, s: score(it.label, q) }; }).filter(function (x) { return x.s > 0; })
      .sort(function (a, b) { return b.s - a.s; }).slice(0, 40).map(function (x) { return x.it; });
    sel = Math.min(sel, Math.max(0, shown.length - 1));
    var ul = $("ul", palette); ul.replaceChildren();
    if (!shown.length) { var e = doc.createElement("li"); e.className = "empty"; e.textContent = "Nothing matches."; ul.appendChild(e); return; }
    shown.forEach(function (it, i) {
      var li = doc.createElement("li"); if (i === sel) li.className = "sel";
      var el = doc.createElement(it.href ? "a" : "button"); if (it.href) el.href = it.href; else el.type = "button";
      var span = doc.createElement("span"); span.textContent = it.label; el.appendChild(span);
      var h = doc.createElement("span"); h.className = "hint"; h.textContent = it.kind; el.appendChild(h);
      el.addEventListener("click", function (ev) { if (!it.href) { ev.preventDefault(); it.run(); } palette.close(); });
      li.appendChild(el); ul.appendChild(li);
    });
  }
  function openPalette() {
    palette = palette || $("#palette"); if (!palette || !palette.showModal) return;
    sheet(false); loadPalette(); $("input", palette).value = ""; sel = 0; render();
    if (!palette.open) palette.showModal();
    $("input", palette).focus();
  }
  doc.addEventListener("keydown", function (e) {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); return; }
    if (e.key === "Escape") sheet(false);
    if (palette && palette.open) {
      if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, shown.length - 1); render(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); render(); }
      else if (e.key === "Enter") { e.preventDefault(); var it = shown[sel]; if (it) { if (it.href) window.location.href = it.href; else it.run(); palette.close(); } }
    }
  });
  doc.addEventListener("input", function (e) { if (palette && palette.open && e.target.closest(".palette")) { sel = 0; render(); } });
  doc.addEventListener("click", function (e) {
    var t = e.target.closest("[data-act]"); if (!t) { if (palette && palette.open && e.target === palette) palette.close(); return; }
    var a = t.getAttribute("data-act");
    if (a === "theme") toggleTheme(); else if (a === "palette") openPalette(); else if (a === "more") sheet(true); else if (a === "sheet-close") sheet(false);
  });

  // ---- live feed (overview) and live chat (room page) over the dashboard SSE stream ----
  // TASK-142: local-time stamps ("3:07 PM", "Mon 11:42 PM" when not today; the full date is the tooltip) and emoji reactions
  var DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  function fmtTs(iso) {
    return window.Fmt ? window.Fmt.when(iso) : "";  // TASK-172: one formatter (fmt.js): "1:29 PM", "Yesterday 1:29 PM", "Nov 24, 1:29 PM"
  }
  function stamp(el) { var t = fmtTs(el.getAttribute("datetime")); if (t) el.textContent = t; }
  function stampAll(scope) { $$("time.ts", scope).forEach(stamp); }
  function tsEl(iso) { var t = doc.createElement("time"); t.className = "ts"; t.setAttribute("datetime", iso || ""); t.title = window.Fmt ? window.Fmt.full(iso) : ""; t.textContent = fmtTs(iso); return t; }
  stampAll();
  function renderReacts(box, id, list, can) {
    box.replaceChildren();
    (list || []).forEach(function (r) {
      var b = doc.createElement("button"); b.type = "button"; b.className = "rchip" + ((r.by || []).indexOf("ayman") >= 0 ? " mine" : "");
      b.setAttribute("data-react", id); b.setAttribute("data-emoji", r.emoji); b.title = (r.by || []).join(", "); if (!can) b.disabled = true;
      b.appendChild(doc.createTextNode(r.emoji + " ")); var s = doc.createElement("span"); s.textContent = String(r.count); b.appendChild(s); box.appendChild(b);
    });
  }
  function csrfPost(url, fields) {
    var f = new URLSearchParams(fields);
    return fetch(url, { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded" }, body: f.toString() });
  }
  function react(id, emoji) {
    csrfPost("/dashboard/messages/" + encodeURIComponent(id) + "/react", { emoji: emoji }).then(function (r) { return r.ok ? r.json() : r.json().then(function (j) { throw new Error((j && (j.detail && (j.detail.message || j.detail))) || r.status); }); }).then(function (j) {
      var box = doc.querySelector('.reacts[data-for="' + id + '"]'); if (box) renderReacts(box, id, j.reactions, true);
    }).catch(function (e) { toast("could not react: " + (e && e.message ? e.message : "error")); });
  }
  var pickerFor = null;
  function closePicker() { var p = doc.getElementById("picker"); if (p) p.hidden = true; pickerFor = null; }
  function openPicker(id, anchor) {
    var p = doc.getElementById("picker"); if (!p) return;
    pickerFor = id; p.hidden = false;
    var r = anchor.getBoundingClientRect(), w = p.offsetWidth || 260, left = Math.max(8, Math.min(window.innerWidth - w - 8, r.left)), top = r.top - p.offsetHeight - 6;
    if (top < 8) top = r.bottom + 6;
    p.style.left = left + "px"; p.style.top = top + "px";
  }
  doc.addEventListener("click", function (e) {
    var chip = e.target.closest ? e.target.closest("[data-react]") : null;
    if (chip) { react(chip.getAttribute("data-react"), chip.getAttribute("data-emoji")); return; }
    var add = e.target.closest ? e.target.closest("[data-pick]") : null;
    if (add) { var same = pickerFor === add.getAttribute("data-pick") && !doc.getElementById("picker").hidden; closePicker(); if (!same) openPicker(add.getAttribute("data-pick"), add); return; }
    var pe = e.target.closest ? e.target.closest("[data-pickemoji]") : null;
    if (pe && pickerFor) { var id = pickerFor; closePicker(); react(id, pe.getAttribute("data-pickemoji")); return; }
    if (!e.target.closest || !e.target.closest("#picker")) closePicker();
  });
  doc.addEventListener("keydown", function (e) { if (e.key === "Escape") closePicker(); });
  // long-press on a bubble (touch) opens the picker; a normal tap or a scroll does not
  (function () {
    var timer = null;
    function cancel() { if (timer) { clearTimeout(timer); timer = null; } }
    doc.addEventListener("pointerdown", function (e) {
      if (e.pointerType === "mouse" || !e.target.closest) return;
      var li = e.target.closest("#feed li[data-id]"); if (!li || e.target.closest("button,a,summary")) return;
      var add = li.querySelector("[data-pick]"); if (!add) return;
      cancel(); timer = setTimeout(function () { timer = null; openPicker(li.getAttribute("data-id"), add); }, 450);
    });
    ["pointerup", "pointermove", "pointercancel", "scroll"].forEach(function (n) { doc.addEventListener(n, cancel, true); });
  })();
  function bubble(m, mine) {
    var li = doc.createElement("li"); if (mine) li.className = "me"; if (m.kind === "system" || m.kind === "status") li.className = "sys";
    if (m.id) li.setAttribute("data-id", m.id);
    var meta = doc.createElement("div"); meta.className = "meta"; var who = doc.createElement("span"); who.className = "who"; who.textContent = (m.from || "") + (m.kind ? " · " + m.kind : ""); meta.appendChild(who); meta.appendChild(doc.createTextNode(" · ")); meta.appendChild(tsEl(m.sent_at));
    var quote = null; if (m.reply_to) { quote = doc.createElement("div"); quote.className = "quote"; var qb = doc.createElement("b"); qb.textContent = m.reply_to.from || ""; quote.appendChild(qb); quote.appendChild(doc.createTextNode(" " + (m.reply_to.snippet || ""))); }
    var body = doc.createElement("div"); body.textContent = m.content;
    if ((m.content || "").length > 240) { var d = doc.createElement("details"); d.className = "long"; var sm = doc.createElement("summary"); sm.textContent = m.content.slice(0, 140) + "… show all"; d.appendChild(sm); d.appendChild(body); body = d; }
    li.appendChild(meta); if (quote) li.appendChild(quote); li.appendChild(body);
    if (m.id && m.kind !== "system" && m.kind !== "status" && doc.getElementById("thread-root")) { var rb = doc.createElement("button"); rb.type = "button"; rb.className = "reply"; rb.textContent = "Reply"; rb.setAttribute("data-reply", m.id); rb.setAttribute("data-from", m.from || ""); li.appendChild(rb); }
    if (m.id && m.kind !== "system" && m.kind !== "status" && doc.getElementById("picker")) { var box = doc.createElement("div"); box.className = "reacts"; box.setAttribute("data-for", m.id); renderReacts(box, m.id, m.reactions, !!doc.getElementById("thread-root")); li.appendChild(box); }
    return li;
  }
  var feed = null, state = null;
  function toBottom() { if (feed) feed.scrollTop = feed.scrollHeight; }
  function nearBottom() { return !feed || feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80; }
  function startFeed() {  // on load, and again for every screen swapped in (nav.js closes the stream of the one left)
    feed = $("#feed"); state = $("#feed-state");
    if ((!feed && !$("#cpane")) || !window.Live) return;  // the Chat tab may get its conversation later, swapped in place
    window.Live.stream("/dashboard/stream", {
      onUp: function () { say("live"); },
      onDown: function () { say("reconnecting…"); },
      onBack: catchUp,
      message: function (e) { var m; try { m = JSON.parse(e.data); } catch (x) { return; } addRow(m); },
      reaction: function (e) {  // TASK-142: the chips of one message changed (anyone, any side): no reload
        var m; try { m = JSON.parse(e.data); } catch (x) { return; }
        feed = $("#feed"); if (!feed) return; var room = feed.getAttribute("data-room");
        if (!room || m.room_id !== room) return;
        var box = feed.querySelector('.reacts[data-for="' + m.message_id + '"]'); if (box) renderReacts(box, m.message_id, m.reactions, !!doc.getElementById("thread-root"));
      }
    });
    toBottom();
  }
  function say(text) { state = $("#feed-state"); if (state) state.textContent = text; }
  // one message into the open feed: from the stream, or from the answer to your own send (whichever is first; never twice)
  function addRow(m) {
    feed = $("#feed"); if (!feed) return; var room = feed.getAttribute("data-room");  // TASK-191: the Chat tab swaps the conversation in place
    if (room && m.room_id !== room) return;
    if (m.id && feed.querySelector(':scope > li[data-id="' + m.id + '"]')) return;
    var stick = nearBottom() || m.from === "ayman";  // do not yank a reader who scrolled up (own posts always follow)
    var li = room && window.Chat ? window.Chat.bubble(m) : bubble(m, m.from === "ayman");  // TASK-170: one chat look
    if (room && li.querySelector) { var rb = li.querySelector(".reacts"); if (rb && m.id) renderReacts(rb, m.id, m.reactions, !!doc.getElementById("thread-root")); }
    if (!room) { li.firstChild.firstChild.textContent = (m.room || "") + " \u00b7 " + (m.from || ""); feed.insertBefore(li, feed.firstChild); } else feed.appendChild(li);
    while (feed.children.length > 200) feed.removeChild(room ? feed.firstChild : feed.lastChild);
    if (room && stick) toBottom();
  }
  var missed = false;  // the stream came back while the conversation was not on screen: fetched once it is
  function catchUp() {
    feed = $("#feed"); if (!feed) return;
    var room = feed.getAttribute("data-room"); if (!room) return catchUpActivity();
    // fetching the pane marks the room read (and the agents are told): only for a conversation the reader sees, never a hidden tab or the
    // one the phone's chat list keeps out of sight
    if (doc.hidden || !feed.getClientRects().length) { missed = true; return; }
    missed = false;
    window.Live.page("/dashboard/chat/pane/" + encodeURIComponent(room)).then(function (page) {
      var cur = $("#feed"); if (!page || !cur || cur.getAttribute("data-room") !== room) return;
      feed = cur; var stick = nearBottom();
      if (window.Live.merge(cur, page.querySelector("#feed")) && stick) toBottom();
    });
  }
  // the activity feed (newest first, no read cursors): put in what a fresh copy of the page has and this one does not
  function catchUpActivity() {
    window.Live.page("/dashboard/activity").then(function (page) {
      var cur = $("#feed"); if (!page || !cur || cur.getAttribute("data-room")) return;
      function at(li) { var s = li.querySelector("time.ts"); return s ? Date.parse(s.getAttribute("datetime")) : 0; }
      Array.prototype.slice.call(page.querySelectorAll("#feed > li[data-id]")).reverse().forEach(function (li) {
        if (cur.querySelector(':scope > li[data-id="' + li.getAttribute("data-id") + '"]')) return;
        var before = Array.prototype.filter.call(cur.children, function (o) { return at(o) <= at(li); })[0] || null;
        cur.insertBefore(doc.importNode(li, true), before);
      });
      var none = cur.querySelector(":scope > li.muted"); if (none && cur.children.length > 1) none.remove();
      while (cur.children.length > 200) cur.removeChild(cur.lastChild);
      if (window.Fmt && window.Fmt.fix) window.Fmt.fix(cur);
    });
  }
  doc.addEventListener("visibilitychange", function () { if (!doc.hidden && missed) catchUp(); });
  window.addEventListener("resize", function () { if (missed) catchUp(); });  // a wider window shows the conversation
  startFeed();
  doc.addEventListener("hub:enter", function () { stampAll(); startFeed(); });
  // the tab strip of Settings and Agents is one line on a phone. The next screen draws it anew: it is put back where he had swiped it, so
  // the tab under his finger does not jump away (NIGHT-1 item 7); the open tab is then scrolled into sight if it is not.
  var swiped = {};
  function note(strip) { if (strip && strip.matches && strip.matches("nav.n-tabs")) swiped[strip.getAttribute("aria-label")] = strip.scrollLeft; }
  doc.addEventListener("scroll", function (e) { note(e.target); }, true);
  // a tap can come before the scroll is reported, and before anything else sees the tap the screen is still the old one
  doc.addEventListener("click", function (e) { note(e.target.closest && e.target.closest("nav.n-tabs")); }, true);
  function tabInSight() {
    var strip = $("nav.n-tabs"), on = strip && strip.querySelector("a.on"); if (!on || strip.scrollWidth <= strip.clientWidth) return;
    var was = swiped[strip.getAttribute("aria-label")]; if (was !== undefined) strip.scrollLeft = was;
    var bell = strip.querySelector(".n-bell"), room = strip.clientWidth - (bell ? bell.offsetWidth + 14 : 0), left = on.offsetLeft - strip.offsetLeft;
    if (left < strip.scrollLeft || left + on.offsetWidth > strip.scrollLeft + room) strip.scrollLeft = left - Math.max(0, (room - on.offsetWidth) / 2);
  }
  tabInSight(); doc.addEventListener("hub:enter", tabInSight); doc.body.addEventListener("htmx:afterSwap", tabInSight);
  // the composer: keep the focus and scroll after a send; Cmd/Ctrl-Enter sends
  // composer.js rebuilds the swapped-in form after this listener (that drops the focus): wait for it, then focus, add the row and scroll in one
  // step, before anything is drawn, so the form keeps its height and the feed does not bounce
  doc.body.addEventListener("htmx:afterSwap", function (e) {
    if (!e.target || e.target.id !== "post-form") return;
    var swapped = e.target;
    Promise.resolve().then(function () {
      var sent = $("#post-form[data-sent]"), t = $("#post-form textarea"); if (t) t.focus();
      if (sent) { try { addRow(JSON.parse(sent.getAttribute("data-sent"))); } catch (x) { /* the stream brings it */ } }
      toBottom(); if ($('[data-qa="post-ok"]', swapped)) toast("sent");
    });
  });
  // Enter sends, Shift+Enter is a newline; never mid-IME composition; blank text does not send. Every message composer (rooms, DMs, replies) is #post-form.
  doc.addEventListener("keydown", function (e) {
    var t = e.target; if (e.key !== "Enter" || !t || !t.matches || !t.matches("#post-form textarea")) return;
    if (e.shiftKey || e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    if (!t.value.trim()) return;
    var f = t.form; if (f && f.requestSubmit) f.requestSubmit(); else { var b = $("button.primary", f); if (b) b.click(); }
  });
  // agents drawer close (kept from the old agents.js)
  doc.addEventListener("click", function (e) { var b = e.target.closest ? e.target.closest("[data-close]") : null; if (!b) return; var el = doc.getElementById(b.getAttribute("data-close")); if (el) el.replaceChildren(); });

  // ---- TASK-109: replies (thread_root), mention chips, agent filter, long-message expand ----
  doc.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target.closest("[data-reply],[data-reply-clear],[data-mention],#agents-top .seg button[data-f]") : null; if (!t) return;
    var root = $("#thread-root"), bar = $("#reply-bar"), who = $("#reply-who");
    if (t.hasAttribute("data-reply") && root) { root.value = t.getAttribute("data-reply"); who.textContent = t.getAttribute("data-from"); bar.hidden = false; var ta = $("#post-form textarea"); if (ta) ta.focus(); }
    else if (t.hasAttribute("data-reply-clear") && root) { root.value = ""; bar.hidden = true; }
    else if (t.hasAttribute("data-mention")) { var m = $("#post-form input[name=mentions]"), id = t.getAttribute("data-mention"); if (m) { var have = m.value.split(/[ ,]+/).filter(Boolean); if (have.indexOf(id) < 0) have.push(id); m.value = have.join(", "); } var ta2 = $("#post-form textarea"); if (ta2) { ta2.value += (ta2.value && !/\s$/.test(ta2.value) ? " " : "") + "@" + id + " "; ta2.focus(); } }
    else if (t.matches("#agents-top .seg button[data-f]")) { $$("#agents-top .seg button[data-f]").forEach(function (b) { b.classList.toggle("on", b === t); }); applyAgentFilter(); }
  });
  doc.addEventListener("click", function (e) {
    var b = e.target.closest ? e.target.closest("[data-copy]") : null; if (!b) return;
    var text = b.getAttribute("data-copy");
    function done(ok) { toast(ok ? "copied " + text : "copy failed: select it by hand"); }
    if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); }); return; }
    var ta = doc.createElement("textarea"); ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0"; doc.body.appendChild(ta); ta.select();
    var ok = false; try { ok = doc.execCommand("copy"); } catch (x) {} doc.body.removeChild(ta); done(ok);
  });
  // AGENTS-FOLD: a machine group is closed unless this viewer opened it. A search opens the groups it finds something in, for as long
  // as it is typed; only a press on the head is remembered. Run again after every refresh (a swapped-in group arrives closed).
  var opened = {}, searched = "", shutInSearch = {}, autoOpened = new WeakSet();
  function wanted(name) {
    if (!(name in opened)) { try { opened[name] = localStorage.getItem("fold.device." + name) === "1"; } catch (x) { opened[name] = false; } }
    return opened[name];
  }
  function fold(query) {
    if (query !== searched) { searched = query; shutInSearch = {}; }
    $$("#agent-groups .device").forEach(function (d) {
      var name = d.getAttribute("data-device");
      d.open = query && shutInSearch[name] ? false : (!!query && !d.hidden) || wanted(name);
      $$("details.sessions", d).forEach(function (s) {
        if (query && $$(".agent-card", s).some(function (c) { return !c.hidden; })) { if (!s.open) { s.open = true; autoOpened.add(s); } }
        else if (autoOpened.has(s)) { s.open = false; autoOpened.delete(s); }
      });
    });
  }
  doc.addEventListener("click", function (e) {  // the keyboard's Enter and Space on a summary arrive as a click too
    var head = e.target.closest ? e.target.closest(".dev-sum") : null; if (!head) return;
    var d = head.parentElement, name = d.getAttribute("data-device"), on = !d.open;  // the toggle happens after this
    if (searched && !on) shutInSearch[name] = true; else delete shutInSearch[name];
    opened[name] = on;
    try { localStorage.setItem("fold.device." + name, on ? "1" : ""); } catch (x) { /* this page only */ }
  });
  function applyAgentFilter() {
    var q = $("#agent-q"); if (!q) return;
    var want = q.value.trim().toLowerCase(), f = ($("#agents-top .seg button[data-f].on") || {getAttribute: function () { return ""; }}).getAttribute("data-f"), shown = 0, total = 0;
    $$("#agent-groups .agent-card").forEach(function (c) {
      total++; var online = c.getAttribute("data-status") !== "offline";
      var ok = (!want || (c.getAttribute("data-name") || "").indexOf(want) >= 0) && (f === "" || (f === "online") === online);
      c.hidden = !ok || c.getAttribute("data-xf") === "1"; if (!c.hidden) shown++;
    });
    $$("#agent-groups .device").forEach(function (d) { d.hidden = !$$(".agent-card", d).some(function (c) { return !c.hidden; }); });
    fold(want);
    var n = $("#agent-count"); if (n) n.textContent = shown + " of " + total + " shown";
  }
  function bindAgentFilter() { var aq = $("#agent-q"); if (aq) { aq.addEventListener("input", applyAgentFilter); applyAgentFilter(); } }
  bindAgentFilter();
  doc.addEventListener("hub:enter", bindAgentFilter);
  doc.body.addEventListener("htmx:afterSwap", applyAgentFilter);
  doc.body.addEventListener("hub:patched", applyAgentFilter);
})();
// agent details drawer: Esc or a click outside it closes it
(function () {
  var doc = document;
  function drawerOpen() { var d = doc.getElementById("drawer"); return d && d.firstElementChild ? d : null; }
  doc.addEventListener("keydown", function (e) { var d = drawerOpen(); if (d && e.key === "Escape") d.replaceChildren(); });
  doc.addEventListener("click", function (e) {
    var d = drawerOpen(); if (!d || d.contains(e.target)) return;
    if (e.target.closest && e.target.closest("[hx-get*='/drawer'],[hx-target='#drawer']")) return; // the button that opens it
    d.replaceChildren();
  });
})();
/* TASK-178: the System pill's panel stays open across the 15 s refresh, and closes on an outside click or Escape. */
(function () {
  "use strict";
  var doc = document;
  doc.body.addEventListener("htmx:beforeSwap", function (e) {
    var t = e.detail && e.detail.target;
    // not while the panel is open, nor while a pill's explanation is being read: the swap would take it away
    if (t && t.id === "statusbar" && t.querySelector(".sys-pill[open], .tp.open, .tp:focus-within, .tp:hover:not(.shut)")) e.detail.shouldSwap = false;
  });
  doc.addEventListener("click", function (e) {
    var d = doc.querySelector(".sys-pill[open]");
    if (d && !d.contains(e.target)) d.removeAttribute("open");
  });
  doc.addEventListener("keydown", function (e) {
    var d = doc.querySelector(".sys-pill[open]");
    if (e.key === "Escape" && d) d.removeAttribute("open");
  });
})();

/* A held Enter or Space answers no question: the press that opened it is still down when its buttons get the keyboard. Each answer
   needs a press of its own. For every question of the console, as a dialog or in the page. */
document.addEventListener("keydown", function (e) {
  if (!e.repeat || (e.key !== "Enter" && e.key !== " ") || !e.target.closest) return;
  if (!e.target.closest("dialog.set-dlg, [data-qa=board-ask], .r-confirm, .confirm")) return;
  if (e.target.matches("textarea") || (e.key === " " && e.target.matches("input:not([type=checkbox]):not([type=radio])"))) return;  // typing
  e.preventDefault(); e.stopPropagation();
}, true);

/* CONSOLE-TAB-GLITCH: a timed poll that brings what is already shown swaps nothing (a request someone asked for always swaps); a [data-steady] region whose shape is unchanged gets
   only its changed text and attributes written, so an opened fold, the focus and the scroll position stay. When the shape did change
   (a row came, went or moved) the region is swapped, and its [data-key] items keep all three. And a tapped tab answers at once on
   iOS (:active needs a touch listener). */
(function () {
  "use strict";
  var doc = document, byId = {}, byNode = new WeakMap();
  doc.addEventListener("touchstart", function () {}, { passive: true });
  // the timer's own request carries no event; a button, `htmx.trigger(…, "refresh")` or a pushed refresh does
  function timed(c) { return !!c && c.verb === "get" && !c.triggeringEvent && /\bevery /.test(c.elt.getAttribute("hx-trigger") || ""); }
  function keep(t, v) { if (t.id) byId[t.id] = v; else byNode.set(t, v); }
  function shaped(a, b) {  // same nodes in the same order (a live region's own text is the viewer's, left alone)
    if (a.nodeName !== b.nodeName) return false;
    if (a.nodeType !== 1 || a.hasAttribute("aria-live")) return true;
    if (a.getAttribute("data-key") !== b.getAttribute("data-key")) return false;  // another item in its place
    if (a.childNodes.length !== b.childNodes.length) return false;
    for (var i = 0; i < a.childNodes.length; i++) if (!shaped(a.childNodes[i], b.childNodes[i])) return false;
    return true;
  }
  var VIEWER = { open: 1, hidden: 1 };  // set on this page, never by the poll
  function patch(a, b) {
    if (a.nodeType !== 1) { if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue; return; }
    Array.prototype.slice.call(a.attributes).forEach(function (x) { if (!VIEWER[x.name] && !b.hasAttribute(x.name)) a.removeAttribute(x.name); });
    Array.prototype.slice.call(b.attributes).forEach(function (x) { if (!VIEWER[x.name] && a.getAttribute(x.name) !== x.value) a.setAttribute(x.name, x.value); });
    if (a.hasAttribute("aria-live")) return;
    for (var i = 0; i < a.childNodes.length; i++) patch(a.childNodes[i], b.childNodes[i]);
  }
  var stay = null;  // over a swap: the item with the keyboard, and the one that keeps its place on the screen
  function item(root, k) { return k ? root.querySelector('[data-key="' + CSS.escape(k) + '"]') : null; }
  function folds(el, f) { for (var d = el && el.closest("details"); d; d = d.parentElement && d.parentElement.closest("details")) f(d); }
  function carry(t, next) {  // what he opened or closed goes into the answer before it is shown
    var mine = Array.prototype.slice.call(t.querySelectorAll("details[data-key]")), k = function (el) { return el.getAttribute("data-key"); };
    mine.forEach(function (d) { var n = item(next, k(d)); if (n && n.nodeName === "DETAILS") n.open = d.open; });
    mine.forEach(function (d) { if (d.open) folds(item(next, k(d)), function (x) { x.open = true; }); });  // it moved into another fold
    var at = t.contains(doc.activeElement) ? doc.activeElement.closest("[data-key]") : null;
    function seen(el) { var r = el.getBoundingClientRect(); return r.height > 0 && r.bottom > 0 && r.top < innerHeight; }
    var mark = at && seen(at) ? at : Array.prototype.filter.call(t.querySelectorAll("[data-key]"), seen)[0];
    stay = { focus: at && k(at), mark: window.scrollY > 0 && mark ? k(mark) : null, top: mark ? mark.getBoundingClientRect().top : 0 };
  }
  doc.body.addEventListener("htmx:afterSwap", function () {
    if (!stay) return;
    var s = stay, el = item(doc, s.focus), mark = item(doc, s.mark); stay = null;
    if (el && doc.activeElement === doc.body) {  // htmx gives the keyboard back by id; what had it is gone: the fold of its item
      var fold = el.closest("details"); if (fold) fold.querySelector("summary").focus({ preventScroll: true });
    }
    var r = mark && mark.getBoundingClientRect(); if (r && r.height) window.scrollBy({ top: r.top - s.top, behavior: "instant" });
  });
  doc.addEventListener("hub:enter", function () { byId = {}; byNode = new WeakMap(); stay = null; });  // a swapped-in screen: nothing seen yet
  doc.body.addEventListener("htmx:beforeRequest", function (e) {
    var c = e.detail.requestConfig;
    // anything but a timer may change what a region shows (an action, a "show hidden", a sort button): forget what was last seen
    if (c && !timed(c)) { byId = {}; byNode = new WeakMap(); }
  });
  doc.body.addEventListener("htmx:beforeSwap", function (e) {
    var d = e.detail, c = d.requestConfig, t = d.target;
    if (!d.shouldSwap || !c || c.verb !== "get" || !t) return;
    var sel = c.elt.getAttribute("hx-select"), shown = d.serverResponse;
    if (sel) {  // only the part this region takes counts: the rest of the answer may change without changing it
      var all = doc.createElement("template"); all.innerHTML = shown;
      var part = all.content.querySelector(sel); if (part) shown = part.outerHTML;
    }
    var now = c.path + "\n" + shown, poll = timed(c);
    var before = t.id ? byId[t.id] : byNode.get(t);
    keep(t, now);
    if (!poll) return;
    if (before === now) { d.shouldSwap = false; return; }
    if (!t.hasAttribute("data-steady")) return;
    var box = doc.createElement("template"); box.innerHTML = d.serverResponse.trim();
    var next = box.content.firstElementChild;
    if (!next) return;
    if (!shaped(t, next)) { carry(t, next); d.serverResponse = box.innerHTML; return; }
    patch(t, next); d.shouldSwap = false;
    doc.body.dispatchEvent(new CustomEvent("hub:patched"));
  });
})();

/* HOME-LAYOUT-A: the count pills' explanations. Hover and keyboard focus are CSS; here: a tap on (i), a long press on the pill (which
   then does not navigate), Escape. A plain tap or click on the pill still navigates. */
(function () {
  "use strict";
  var doc = document, timer = 0, held = null, HOLD_MS = 500;
  function pill(e) { return e.target && e.target.closest ? e.target.closest(".tp") : null; }
  function close(except) {
    Array.prototype.forEach.call(doc.querySelectorAll(".tp.open"), function (tp) {
      if (tp !== except) { tp.classList.remove("open"); tp.querySelector(".pl-i").setAttribute("aria-expanded", "false"); }
    });
  }
  function only(tp) {  // at most one explanation: no other pill stays open, or focused (focus shows it too)
    close(tp);
    var at = doc.activeElement, other = at && at.closest ? at.closest(".tp") : null;
    if (other && other !== tp) at.blur();
  }
  function open(tp, on) {
    if (on) only(tp); else close(tp);
    tp.classList.toggle("open", on);
    tp.classList.toggle("shut", !on);
    tp.querySelector(".pl-i").setAttribute("aria-expanded", String(on));
  }
  doc.addEventListener("focusin", function (e) { var tp = pill(e); if (tp) close(tp); });  // Tab to another pill closes the open one
  doc.addEventListener("click", function (e) {  // capture: before the soft navigation sees the link
    var tp = pill(e);
    if (!tp) { close(); return; }
    var info = e.target.closest(".pl-i");
    if (info) {
      var show = !tp.classList.contains("open");
      e.preventDefault();
      open(tp, show);
      if (!show && e.detail) info.blur();  // closed by a tap or a click: no focus left behind to show it again (keys keep it)
      return;
    }
    if (held === tp) e.preventDefault();  // the click that ends a long press
    held = null;
  }, true);
  doc.addEventListener("touchstart", function (e) {
    var tp = pill(e);
    held = null;
    clearTimeout(timer);
    if (!tp || e.target.closest(".pl-i")) return;
    timer = setTimeout(function () { held = tp; open(tp, true); }, HOLD_MS);
  }, { passive: true, capture: true });
  ["touchend", "touchmove", "touchcancel"].forEach(function (name) {
    doc.addEventListener(name, function () { clearTimeout(timer); }, { passive: true, capture: true });
  });
  doc.addEventListener("contextmenu", function (e) { if (held && pill(e) === held) e.preventDefault(); });
  doc.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    // only what is showing: another pill marked "shut" would stay silent the next time it is pointed at
    Array.prototype.forEach.call(doc.querySelectorAll(".tp.open, .tp:hover, .tp:focus-within"), function (tp) { open(tp, false); });
  });
  ["focusout", "mouseout"].forEach(function (name) {  // gone from the pill, pointer AND focus: a "shut" is over
    doc.addEventListener(name, function (e) {
      var tp = pill(e);
      if (!tp || (e.relatedTarget && tp.contains(e.relatedTarget))) return;
      if (name === "mouseout" ? !tp.contains(doc.activeElement) : !tp.matches(":hover")) tp.classList.remove("shut");
    });
  });
})();
