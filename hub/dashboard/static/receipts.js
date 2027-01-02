/* Read receipts + "working on it" (TASK-183) for Ayman's own messages, in every chat feed (ul.bubbles[data-room]): the Chat tab,
   the team Messages panel. Server-computed (GET /dashboard/receipts?room=<id>: ids, states and times, never message text);
   refreshed when the dashboard stream says a receipt changed ("receipt" event) or a message arrived. Everything is put into the
   page with textContent / SVG nodes: no innerHTML. */
(function () {
  "use strict";
  var doc = document, es = null, timers = new WeakMap(), SVGNS = "http://www.w3.org/2000/svg", RANK = { sent: 0, delivered: 1, queued: 1, read: 2, working: 3, replied: 4 };
  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function tick(double) {
    var s = doc.createElementNS(SVGNS, "svg"); s.setAttribute("viewBox", "0 0 18 12"); s.setAttribute("class", "tick"); s.setAttribute("aria-hidden", "true");
    function p(d) { var x = doc.createElementNS(SVGNS, "path"); x.setAttribute("d", d); s.appendChild(x); }
    p("M1.5 6.5l3.4 3.4L11 2.5"); if (double) p("M7.4 8.4l1.5 1.5 6.6-7.4");
    return s;
  }
  function clock(iso) { return window.Fmt && iso ? window.Fmt.time(iso) : ""; }
  // TASK-213: "~2 min" only when the hub has an estimate; never a made-up one
  function wait(s) { return s == null ? "" : s < 60 ? " \u00b7 under a minute" : " \u00b7 ~" + Math.round(s / 60) + " min"; }
  function feeds() { return Array.prototype.slice.call(doc.querySelectorAll("ul.bubbles[data-chat][data-room]:not(.lib-feed)")); }
  function initials(id) { var p = String(id || "?").replace(/[^A-Za-z0-9]+/g, " ").trim().split(" ").filter(Boolean); return ((p[0] || "?").charAt(0) + (p.length > 1 ? p[p.length - 1].charAt(0) : (p[0] || "").charAt(1))).toUpperCase().slice(0, 2); }
  function hue(id) { var h = 0, s = String(id || ""); for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 360; return h; }

  // what the status line says for one message
  function summary(e) {
    var st, text, title = [];
    (e.recipients || []).forEach(function (r) {
      var w = r.state === "replied" ? "replied " + clock(r.replied_at) : r.state === "working" ? "working on it" : r.read_at ? "read " + clock(r.read_at) : r.state === "queued" ? "queued" + wait(r.eta_s) : r.delivered_at ? "delivered " + clock(r.delivered_at) : "sent";
      title.push(r.agent + ": " + w);
    });
    if (e.total <= 1) {
      var r = (e.recipients || [])[0] || { state: "sent" }; st = r.state;
      text = st === "replied" ? "Replied " + clock(r.replied_at) : st === "working" ? "Read " + clock(r.read_at) + " · working on it" : st === "read" ? "Read " + clock(r.read_at) : st === "queued" ? "Queued" + wait(r.eta_s) : st === "delivered" ? "Delivered" : "Sent";
    } else {
      st = e.read >= e.total ? "read" : e.read > 0 ? "read" : e.delivered > 0 ? "delivered" : "sent";
      if (e.working) st = "working";
      text = e.read > 0 ? "Read by " + e.read + " of " + e.total : e.delivered > 0 ? "Delivered to " + e.delivered + " of " + e.total : "Sent";
      if (e.working) text += " · " + e.working + " working on it"; else if (e.replied) text += " · " + e.replied + " replied";
      if (e.queued) { text += " · queued for " + e.queued + wait(e.eta_s); if (!e.read) st = "queued"; }
    }
    return { state: st, text: text, title: title.join("\n"), full: e.total > 1 && e.read >= e.total };
  }
  function line(e, prominent) {
    var s = summary(e), box = el("div", "rcpt r-" + s.state + (prominent ? " last" : "")), n = RANK[s.state] >= 1;
    box.setAttribute("data-rcpt", s.state);
    var head = e.total > 1 ? el("button", "rhead") : el("span", "rhead"); if (head.tagName === "BUTTON") { head.type = "button"; head.setAttribute("aria-expanded", "false"); }
    head.appendChild(tick(n)); head.appendChild(el("span", "rtext", s.text));
    head.title = s.title; head.setAttribute("aria-label", s.text + (s.title ? ". " + s.title.replace(/\n/g, "; ") : ""));
    box.appendChild(head);
    if (e.total > 1) {
      var list = el("ul", "rlist"); list.hidden = true;
      (e.recipients || []).forEach(function (r) {
        var li = el("li", "r-" + r.state); li.appendChild(el("b", null, r.agent));
        li.appendChild(el("span", null, r.state === "replied" ? "replied " + clock(r.replied_at) : r.state === "working" ? "working on it" : r.read_at ? "read " + clock(r.read_at) : r.state === "queued" ? "queued" + wait(r.eta_s) : r.delivered_at ? "delivered" : "not delivered yet"));
        list.appendChild(li);
      });
      box.appendChild(list);
      head.addEventListener("click", function () { var open = list.hidden; list.hidden = !open; head.setAttribute("aria-expanded", open ? "true" : "false"); });
    }
    return box;
  }
  function typing(names) {
    var li = el("li", "wk"); li.setAttribute("data-working", names.join(","));
    var av = el("span", "av", initials(names[0])); av.style.setProperty("--h", hue(names[0])); av.setAttribute("aria-hidden", "true");
    var b = el("div", "wkbody"), d = el("span", "dots"); d.setAttribute("aria-hidden", "true"); for (var i = 0; i < 3; i++) d.appendChild(el("i"));
    var label = names.length === 1 ? names[0] + " is working on it" : names.length === 2 ? names[0] + " and " + names[1] + " are working on it" : names.length + " agents are working on it";
    b.appendChild(d); b.appendChild(el("span", "wktext", label));
    li.appendChild(av); li.appendChild(b); li.setAttribute("role", "status"); li.setAttribute("aria-label", label);
    return li;
  }
  function stuck(ul) { return ul.scrollHeight - ul.scrollTop - ul.clientHeight < 80; }
  function apply(ul, data) {
    var stick = stuck(ul), mine = Array.prototype.slice.call(ul.querySelectorAll(":scope > li.msg.me[data-id]")).slice(-30);
    var openIds = {}; Array.prototype.forEach.call(ul.querySelectorAll(".rcpt .rhead[aria-expanded='true']"), function (h) { var li = h.closest("li.msg"); if (li) openIds[li.getAttribute("data-id")] = 1; });
    ul.setAttribute("data-rcpts", "");  // chat.js holds no more room from here on
    Array.prototype.forEach.call(ul.querySelectorAll(".rcpt"), function (r) { r.remove(); });
    mine.forEach(function (li, i) {
      var id = li.getAttribute("data-id"), e = data.messages && data.messages[id];
      if (!e) { if (i !== mine.length - 1) return; e = { total: 1, recipients: [], read: 0, delivered: 0 }; }  // just sent, not on the server's list yet
      var box = line(e, i === mine.length - 1), body = li.querySelector(".mbody"); if (!body) return;
      var held = body.querySelector(".rcpt-room"); if (held) held.remove();  // a message that gets no line keeps its room: nothing moves
      body.appendChild(box);
      if (openIds[id]) { var h = box.querySelector("button.rhead"); if (h) h.click(); }
    });
    var old = ul.querySelector(":scope > li.wk"); if (old) old.remove();
    var w = data.working || [], last = mine[mine.length - 1];
    if (w.length && last) { ul.appendChild(typing(w)); }
    // at once, as every move the code makes: a glide still running pushed the text of who had begun to read up
    if (stick) { if (window.Chat && window.Chat.bottom) window.Chat.bottom(ul); else ul.scrollTop = ul.scrollHeight; }
    var live = w.length || (data.messages && Object.keys(data.messages).some(function (k) { var m = data.messages[k]; return m.replied < m.total; }));
    ul.__live = !!live;
  }
  function refresh(ul) {
    var room = ul.getAttribute("data-room"); if (!room || ul.__busy) { if (ul.__busy) ul.__again = true; return; }
    ul.__busy = true;
    fetch("/dashboard/receipts?room=" + encodeURIComponent(room), { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (!d || !doc.contains(ul)) return;
        if (stuck(ul) || !window.Chat || !window.Chat.keep) apply(ul, d);
        else window.Chat.keep(ul, function () { apply(ul, d); });  // read further up: the lines they add above do not push the text away
      })
      .catch(function () { /* quiet: the next event retries */ })
      .then(function () { ul.__busy = false; if (ul.__again) { ul.__again = false; refresh(ul); } });
  }
  function later(ul, ms) { clearTimeout(timers.get(ul)); timers.set(ul, setTimeout(function () { refresh(ul); }, ms)); }
  function all(ms) { feeds().forEach(function (ul) { later(ul, ms); }); }
  function connect() {
    if (es || !window.Live || !feeds().length) return;
    es = window.Live.stream("/dashboard/stream", {
      receipt: function () { all(250); },
      message: function () { all(600); },  // a new message (mine: show "Sent"; theirs: "Replied")
      onBack: function () { all(100); }
    });
  }
  function scan() { feeds().forEach(function (ul) { if (!ul.__rc) { ul.__rc = true; } refresh(ul); }); connect(); }
  setInterval(function () { feeds().forEach(function (ul) { if (ul.__live && !doc.hidden) refresh(ul); }); }, 60000);  // "working" fades after ~10 min of silence
  doc.addEventListener("visibilitychange", function () { if (!doc.hidden) all(100); });
  doc.addEventListener("DOMContentLoaded", scan);
  doc.addEventListener("hub:leave", function () { es = null; });  // live.js ends the streams with the screen
  doc.addEventListener("hub:enter", function () { scan(); });
  if (doc.readyState !== "loading") scan();
  doc.body && doc.body.addEventListener("htmx:afterSwap", function () { setTimeout(scan, 50); });
  window.Receipts = { refresh: all, summary: summary };
})();
