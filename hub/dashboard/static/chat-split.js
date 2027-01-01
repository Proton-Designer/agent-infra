/* TASK-191: behaviour of the Chat tab (design C): swapping the conversation in place, the phone list/conversation toggle, the row
   menu (⋯, long-press, right-click), select mode for the bulk bar, "+N" pinned tiles, readable times, and a live chat list.
   Previews and names are peer text: they are only ever put into the page with textContent. */
(function () {
  "use strict";
  var doc = document, root = doc.getElementById("chat"), list = doc.getElementById("rooms"), pane = doc.getElementById("cpane");
  if (!root || !list || !pane) return;
  var Fmt = window.Fmt;
  function $(s, r) { return (r || doc).querySelector(s); }
  function $$(s, r) { return Array.prototype.slice.call((r || doc).querySelectorAll(s)); }

  // ---------------------------------------------------------------- readable times: 4:02 PM / Yesterday / Mon / Nov 24
  function nice(iso) {
    var d = new Date(iso); if (!Fmt || isNaN(d.getTime())) return null;  // no formatter: the server's text stays
    var days = Fmt.daysAgo(d);
    if (days <= 0) return Fmt.time(d);
    if (days === 1) return "Yesterday";
    if (days < 7) return Fmt.weekday(d);
    return Fmt.date(d);
  }
  function times() { $$(".ctime", list).forEach(function (t) { var s = nice(t.getAttribute("data-dt")); if (s) t.textContent = s; }); }
  times();
  list.addEventListener("rl:rows", times);  // a fold's rows arrived (rooms-list.js)

  // ---------------------------------------------------------------- opening a conversation in place
  function mark(id) {
    $$(".crow.active, .tile.active", list).forEach(function (e) { e.classList.remove("active"); });
    $$('.crow[data-id="' + id + '"], .tile[data-id="' + id + '"]', list).forEach(function (e) {
      e.classList.add("active"); e.classList.remove("has-unread");
      var u = $(".unread, .ub", e); if (u) u.remove();
    });
  }
  doc.body.addEventListener("htmx:afterSwap", function (e) {
    if (!e.target || e.target.id !== "cpane") return;
    var cp = $(".cp", pane); if (cp) mark(cp.getAttribute("data-room"));
    root.setAttribute("data-view", "pane"); root.setAttribute("data-landing", "0");
  });
  // the phone back button: list again, address bar back to /dashboard/channels. Heard on the pane, before the shell (nav.js, on the
  // document) would load the whole list anew: that answer came late and closed the chat that was tapped meanwhile
  pane.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-cp-back]"); if (!b) return;
    e.preventDefault(); root.setAttribute("data-view", "list");
    if (window.history && history.pushState) history.pushState({ chat: "list" }, "", "/dashboard/channels");
  });
  // back / forward are the shell's (nav.js): it draws the address that is shown
  var cp0 = $(".cp", pane); if (cp0) mark(cp0.getAttribute("data-room"));

  // ---------------------------------------------------------------- "+N" pinned tiles
  doc.addEventListener("click", function (e) {
    var m = e.target.closest && e.target.closest("[data-pins-more]"); if (!m) return;
    var open = m.getAttribute("aria-expanded") !== "true";
    m.setAttribute("aria-expanded", open ? "true" : "false");
    $$(".tile-extra", list).forEach(function (x) { x.hidden = !open; });
  });

  // ---------------------------------------------------------------- the row menu: ⋯ button, long-press, right-click
  function closeMenus(except) {
    $$(".cmenu-pop", list).forEach(function (p) { if (p !== except) { p.hidden = true; var b = p.previousElementSibling; if (b && b.classList.contains("cmenu")) b.setAttribute("aria-expanded", "false"); } });
  }
  function toggleMenu(li, force) {
    var pop = $(".cmenu-pop", li), btn = $(".cmenu", li); if (!pop) return;
    var open = force != null ? force : pop.hidden; closeMenus(open ? pop : null);
    pop.hidden = !open; if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) { var f = $("button", pop); if (f) f.focus(); }
  }
  list.addEventListener("click", function (e) {
    var b = e.target.closest(".cmenu"); if (b) { e.preventDefault(); toggleMenu(b.closest("li.crow")); return; }
    var sel = e.target.closest("[data-select]"); if (sel) { var li = sel.closest("li.crow"); closeMenus(); setSelecting(true); var c = $(".rl-check", li); if (c) { c.checked = true; c.dispatchEvent(new Event("change", { bubbles: true })); } return; }
    if (e.target.closest(".cmenu-pop button")) { closeMenus(); return; }
  });
  doc.addEventListener("click", function (e) { if (!e.target.closest || !e.target.closest(".crow")) closeMenus(); });
  doc.addEventListener("keydown", function (e) { if (e.key === "Escape") closeMenus(); });
  list.addEventListener("contextmenu", function (e) { var li = e.target.closest("li.crow"); if (li) { e.preventDefault(); toggleMenu(li, true); } });
  var press = null;
  list.addEventListener("touchstart", function (e) { var li = e.target.closest("li.crow"); if (!li || selecting()) return; press = setTimeout(function () { press = null; toggleMenu(li, true); }, 520); }, { passive: true });
  ["touchend", "touchmove", "touchcancel"].forEach(function (n) { list.addEventListener(n, function () { if (press) { clearTimeout(press); press = null; } }, { passive: true }); });

  // ---------------------------------------------------------------- select mode (bulk bar: Pin / Unpin / Archive / Unarchive / Delete)
  var bar = doc.getElementById("rl-bar");
  function selecting() { return list.classList.contains("selecting"); }
  function checked() { return $$(".rl-check:checked", list); }
  function sync() {
    if (!bar) return;
    var c = checked(), pinned = c.filter(function (x) { return x.getAttribute("data-pinned") === "1"; }).length;
    bar.hidden = !(selecting() || c.length);
    var pin = $("#rl-b-pin", bar), unpin = $("#rl-b-unpin", bar);
    if (pin) pin.hidden = c.length === 0 || pinned === c.length;
    if (unpin) unpin.hidden = pinned === 0;
  }
  function setSelecting(on) {
    list.classList.toggle("selecting", on);
    if (!on) list.dispatchEvent(new CustomEvent("rl:cancel"));  // rooms-list.js: ticks still waiting for rows are dropped
    if (!on) $$(".rl-check", list).forEach(function (c) { c.checked = false; });
    var ev = new Event("change", { bubbles: true }); var first = $(".rl-check", list); if (first && !on) first.dispatchEvent(ev);
    setTimeout(sync, 0);
  }
  var selBtn = doc.getElementById("rl-select");
  if (selBtn) selBtn.addEventListener("click", function () { var d = selBtn.closest("details"); if (d) d.open = false; setSelecting(!selecting()); });
  var done = doc.getElementById("rl-b-clear");
  if (done) done.addEventListener("click", function () { setSelecting(false); });
  list.addEventListener("change", function () { setTimeout(sync, 0); });
  // while selecting, a click on a row toggles its checkbox instead of opening the chat (capture: htmx never sees it)
  list.addEventListener("click", function (e) {
    if (!selecting()) return;
    var a = e.target.closest(".crl"); if (!a) return;
    e.preventDefault(); e.stopPropagation();
    var c = $(".rl-check", a.closest("li")); if (c) { c.checked = !c.checked; c.dispatchEvent(new Event("change", { bubbles: true })); }
  }, true);
  doc.addEventListener("click", function (e) { var d = $(".cl-more[open]", list); if (d && !d.contains(e.target)) d.open = false; });

  // ---------------------------------------------------------------- the list stays live: preview, time, unread, newest first
  function preview(m) {
    var t = window.Fmt.plain(m.content || "").replace(/\s+/g, " ").trim(); if (t.length > 110) t = t.slice(0, 110) + "…";
    return (m.from === "ayman" ? "You: " : "") + t;
  }
  function bump(el, n) {
    var badge = $(".unread, .ub", el);
    if (!badge) { badge = doc.createElement("span"); badge.className = el.classList.contains("tile") ? "ub" : "unread"; (el.classList.contains("tile") ? $(".cav", el) : el).appendChild(badge); }
    badge.textContent = String((parseInt(badge.textContent, 10) || 0) + n);
  }
  function onMessage(m) {
    if (!m || !m.room_id || m.kind === "system" || m.kind === "status") return;
    var open = $(".cp", pane) && $(".cp", pane).getAttribute("data-room") === m.room_id, mine = m.from === "ayman";
    var tile = $('.tile[data-id="' + m.room_id + '"]', list), row = $('.crow[data-id="' + m.room_id + '"]', list);
    if (tile && !open && !mine) { bump(tile, 1); var sub = $(".tsub", tile); if (sub) { sub.textContent = nice(m.sent_at) || "now"; sub.classList.remove("wk"); } }
    if (!row) return;
    var prev = $(".cprev", row); if (prev) prev.textContent = preview(m);
    var t = $(".ctime", row); if (t) { t.setAttribute("data-dt", m.sent_at || ""); t.textContent = nice(m.sent_at) || "now"; }
    if (!open && !mine) { row.classList.add("has-unread"); bump(row.querySelector(".crl"), 1); }
    var ul = row.parentNode, group = ul && ul.closest(".cgroup");
    if (group) {  // newest first, and a chat that spoke today belongs under Today
      var today = $('.cgroup[data-sec="today"] ul', list) || ul;
      today.insertBefore(row, today.firstChild);
    }
  }
  // after the stream was down: the previews, times and unread marks of the rows shown here, from a fresh copy of the list
  function catchUp() {
    if (!window.Live) return;
    window.Live.page("/dashboard/channels").then(function (page) {
      if (!page) return;
      $$(".crow[data-id], .tile[data-id]", list).forEach(function (old) {
        var fresh = page.querySelector((old.classList.contains("tile") ? ".tile" : ".crow") + '[data-id="' + old.getAttribute("data-id") + '"]'); if (!fresh) return;
        [".cprev", ".ctime", ".tsub"].forEach(function (s) {
          var a = $(s, old), b = fresh.querySelector(s); if (!a || !b) return;
          a.textContent = b.textContent; if (b.hasAttribute("data-dt")) a.setAttribute("data-dt", b.getAttribute("data-dt"));
        });
        var cp = $(".cp", pane), open = cp && cp.getAttribute("data-room") === old.getAttribute("data-id");
        var had = $(".unread, .ub", old), now = fresh.querySelector(".unread, .ub");
        if (had) had.remove();
        old.classList.toggle("has-unread", !open && fresh.classList.contains("has-unread"));
        if (now && !open) (old.classList.contains("tile") ? $(".cav", old) : $(".crl", old)).appendChild(doc.importNode(now, true));
      });
      times();
    });
  }
  if (window.Live) {
    window.Live.stream("/dashboard/stream", {
      message: function (e) { var m; try { m = JSON.parse(e.data); } catch (x) { return; } onMessage(m); },
      onBack: catchUp
    });
  }
  // the desktop landing really shows the open chat: only now tell the hub it was read (the phone landing shows the list)
  if (root.getAttribute("data-landing") === "1" && cp0 && window.matchMedia && window.matchMedia("(min-width: 801px)").matches) {
    var rid = cp0.getAttribute("data-room");
    fetch("/dashboard/chat/read/" + encodeURIComponent(rid), { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true" } })
      .then(function (r) { if (r.ok) mark(rid); }).catch(function () { /* the next visit retries */ });
  }
  setInterval(times, 60000);
  sync();
})();
