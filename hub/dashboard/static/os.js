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
    items = PAGES.map(function (p) { return { label: p[0], href: p[1], kind: p[2] }; });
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
  function bubble(m, mine) {
    var li = doc.createElement("li"); if (mine) li.className = "me"; if (m.kind === "system" || m.kind === "status") li.className = "sys";
    var meta = doc.createElement("div"); meta.className = "meta"; meta.textContent = (m.from || "") + (m.kind ? " · " + m.kind : ""); meta.title = m.sent_at || "";
    var body = doc.createElement("div"); body.textContent = m.content;
    li.appendChild(meta); li.appendChild(body); return li;
  }
  var feed = $("#feed"), state = $("#feed-state");
  function toBottom() { if (feed) feed.scrollTop = feed.scrollHeight; }
  if (feed && window.EventSource) {
    var room = feed.getAttribute("data-room");
    var es = new EventSource("/dashboard/stream");
    es.addEventListener("hello", function () { if (state) state.textContent = "live"; });
    es.addEventListener("message", function (e) {
      var m; try { m = JSON.parse(e.data); } catch (x) { return; }
      if (room && m.room_id !== room) return;
      var li = bubble(m, m.from === "ayman");
      if (!room) { var meta = li.firstChild; meta.textContent = (m.room || "") + " · " + (m.from || ""); feed.insertBefore(li, feed.firstChild); } else feed.appendChild(li);
      while (feed.children.length > 200) feed.removeChild(room ? feed.firstChild : feed.lastChild);
      if (room) toBottom();
    });
    es.addEventListener("lagging", function () { if (state) state.textContent = "lagging: reload the page"; es.close(); });
    es.onerror = function () { if (state) state.textContent = "reconnecting…"; };
    toBottom();
  }
  // the composer: keep the focus and scroll after a send; Cmd/Ctrl-Enter sends
  doc.body.addEventListener("htmx:afterSwap", function (e) { if (e.target && e.target.id === "post-form") { var t = $("#post-form textarea"); if (t) t.focus(); toBottom(); if ($(".ok", e.target)) toast("sent"); } });
  doc.addEventListener("keydown", function (e) { if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && e.target.matches && e.target.matches("#post-form textarea")) { var b = $("#post-form button.primary"); if (b) b.click(); } });
  // agents drawer close (kept from the old agents.js)
  doc.addEventListener("click", function (e) { var b = e.target.closest ? e.target.closest("[data-close]") : null; if (!b) return; var el = doc.getElementById(b.getAttribute("data-close")); if (el) el.replaceChildren(); });
})();
