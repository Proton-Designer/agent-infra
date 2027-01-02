/* The one chat look for the whole console (TASK-170): room and DM feeds, the team Messages panel and the Brain librarian chat.
   Server templates (console/_chat_msg.html) and live events (Chat.bubble) produce the same minimal <li>; Chat.enhance() then adds
   everything else, so both paths look identical: grouping by sender within 5 minutes, day separators, avatar + name + local time,
   safe markdown-ish text, hover/focus action bar (react, reply, copy), "New messages" divider, and a
   "Jump to latest" pill (auto-scroll only when already at the bottom).
   Message text is untrusted peer content: it is ONLY ever put into the page through textContent / text nodes. Never innerHTML. */
(function () {
  "use strict";
  var doc = document, GROUP_MS = 5 * 60 * 1000, LONG_PX = 700;
  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }

  // ---------------------------------------------------------------- small helpers
  function initials(id) {
    var p = String(id || "?").replace(/[^A-Za-z0-9]+/g, " ").trim().split(" ").filter(Boolean);
    return ((p[0] || "?").charAt(0) + (p.length > 1 ? p[p.length - 1].charAt(0) : (p[0] || "").charAt(1))).toUpperCase().slice(0, 2);
  }
  function hue(id) { var h = 0, s = String(id || ""); for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 360; return h; }
  function clock(d) { return window.Fmt ? window.Fmt.time(d) : ""; }  // 12-hour in the hub's zone ("1:29 PM CT"), fmt.js
  function dayKey(d) { return window.Fmt ? window.Fmt.dayKey(d) : d.toISOString().slice(0, 10); }
  function dayLabel(d) {
    return window.Fmt ? window.Fmt.date(d) : dayKey(d);  // "Today" / "Yesterday" / "Nov 24"
  }
  function when(li) { var t = Date.parse(li.getAttribute("data-ts") || ""); return isNaN(t) ? null : new Date(t); }

  // ---------------------------------------------------------------- safe markdown-ish rendering (text nodes only)
  // ---------------------------------------------------------------- ID chips (TASK-197): long opaque ids become "abcd…wxyz" chips (copy on click, full id in the title)
  var ULID = /^[0-7][0-9A-HJKMNP-TV-Z]{25}$/, SHA = /^[0-9a-f]{7,40}$/, TOKEN = /[A-Za-z0-9_-]{7,44}/g;
  // A letter run that reads as words (User, By, Authentication, SQL, xx) is an identifier or a word, never a random id. An acronym only counts
  // when a Capitalized word (or the end) follows it, so a random run like "CMrmnOQGeyAH" does not parse.
  var WORDY_RUN = /^(?:[A-Z]?[a-z]{2,}|[A-Z][a-z]|[A-Z]{2,}(?=[A-Z][a-z]+|$))+$/;
  function wordy(t) { var runs = t.match(/[A-Za-z]+/g) || []; return runs.length > 0 && runs.every(function (r) { return WORDY_RUN.test(r); }); }
  function longestLetters(t) { var n = 0; (t.match(/[A-Za-z]+/g) || []).forEach(function (r) { n = Math.max(n, r.length); }); return n; }
  function shaLike(t) {   // real shas are random hex: plenty of digits, no letter run that spells a word (decade1, added01, face2face, c0ffee1)
    if (!SHA.test(t) || /^\d+e\d+$/i.test(t)) return false;
    var digits = (t.match(/\d/g) || []).length;
    return digits >= Math.ceil(t.length * 0.3) && (t.length > 12 || longestLetters(t) <= 3);
  }
  function idKind(t) {
    var dg = /\d/.test(t), lt = /[A-Za-z]/.test(t); if (!dg || !lt) return null;
    if (ULID.test(t)) return "ulid";
    if (shaLike(t)) return "sha";
    if (t.length >= 25 && (t.match(/\d/g) || []).length >= 2 && /[a-z]/.test(t) && /[A-Z]/.test(t) && (t.match(/[-_]/g) || []).length <= 2 && !/^[-_]|[-_]$/.test(t) && !wordy(t)) return "drive";   // mixed case like a real Drive id; lowercase-hyphen names and CamelCase identifiers never match
    return null;
  }
  var AFTER_NOTE = /(?:["\u201d\u2019']\s*[(\[:,\u2014\u2013-]*|\)\s*[:,\u2014\u2013-]?)\s*$/;   // a Drive id right after a quoted/parenthesized note name stays as written
  function chip(parent, id, kind) {
    var c = el("button", "idchip " + kind, id.slice(0, 4) + "\u2026" + id.slice(-4)); c.type = "button"; c.title = id + " (click to copy)"; c.setAttribute("data-id", id);
    c.addEventListener("click", function (e) { e.preventDefault(); copy(id, c); }); parent.appendChild(c);
    if (kind === "drive") { var a = el("a", "idopen", "\u2197"); a.href = "https://drive.google.com/open?id=" + encodeURIComponent(id); a.target = "_blank"; a.rel = "noopener noreferrer nofollow"; a.title = "Open in Google Drive"; a.setAttribute("aria-label", "Open in Google Drive"); parent.appendChild(a); }
  }
  function chipText(parent, str) {   // plain text with chips where an id stands alone
    var last = 0, m; TOKEN.lastIndex = 0;
    while ((m = TOKEN.exec(str))) {
      var t = m[0], a = m.index, b = a + t.length, pc = a ? str.charAt(a - 1) : "", nc = str.charAt(b), nn = str.charAt(b + 1);
      if (/[A-Za-z0-9_\-.\/\\@:#=%~]/.test(pc) || nc === "/" || nc === "\\" || nc === "@" || nc === ":" && /[A-Za-z0-9\/]/.test(nn) || nc === "." && /[A-Za-z0-9]/.test(nn) || /[A-Za-z0-9_-]/.test(nc)) continue;
      var kind = idKind(t); if (!kind) continue;
      if (kind === "drive" && AFTER_NOTE.test(str.slice(Math.max(0, a - 80), a))) continue;
      if (a > last) parent.appendChild(doc.createTextNode(str.slice(last, a)));
      chip(parent, t, kind); last = b;
    }
    if (last < str.length) parent.appendChild(doc.createTextNode(str.slice(last)));
  }
  var LINK = /https?:\/\/[^\s<>"')\]]+[^\s<>"')\].,;:!?]/;
  function plain(parent, str) { chipText(parent, str); }
  function inline(parent, text) {
    // `code`, **bold**, *italic*, [label](http…), bare http(s) links, @mentions: found left to right, everything else is a text node
    var re = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(\*[^*\n]+\*)|(\[[^\]\n]+\]\(https?:\/\/[^\s)]+\))|(https?:\/\/[^\s<>"')\]]+[^\s<>"')\].,;:!?])|(@[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?)/g, last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) plain(parent, text.slice(last, m.index));
      var t = m[0];
      if (m[1]) { var cs = t.slice(1, -1), ck = /^[A-Za-z0-9_-]{7,44}$/.test(cs) ? idKind(cs) : null; if (ck) chip(parent, cs, ck); else parent.appendChild(el("code", null, cs)); }   // `id` in backticks becomes a chip too
      else if (m[2]) parent.appendChild(el("strong", null, t.slice(2, -2)));
      else if (m[3]) parent.appendChild(el("em", null, t.slice(1, -1)));
      else if (m[4]) { var k = t.indexOf("]("), a = el("a", null, t.slice(1, k)); a.href = t.slice(k + 2, -1); a.target = "_blank"; a.rel = "noopener noreferrer nofollow"; parent.appendChild(a); }
      else if (m[6]) { if (m.index > 0 && /[A-Za-z0-9_.@\/\\]/.test(text.charAt(m.index - 1))) parent.appendChild(doc.createTextNode(t)); else parent.appendChild(el("span", "mention", t)); }  // @name (not inside an email or a word)
      else { var b = el("a", null, t); b.href = t; b.target = "_blank"; b.rel = "noopener noreferrer nofollow"; parent.appendChild(b); }
      last = m.index + t.length;
    }
    if (last < text.length) plain(parent, text.slice(last));
  }
  var TSEP = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/;
  function cells(ln) { var t = ln.trim(); if (t.charAt(0) === "|") t = t.slice(1); if (t.charAt(t.length - 1) === "|") t = t.slice(0, -1); return t.split("|").map(function (c) { return c.trim(); }); }
  function sentenceEnd(str) { var m = /[.!?](?=\s)/.exec(str); return m ? m.index + 1 : -1; }
  function render(host, raw, opts) {
    host.replaceChildren();
    var lede = !!(opts && opts.lede), lines = String(raw == null ? "" : raw).replace(/\r\n?/g, "\n").split("\n"), i = 0, para = [];
    function flush() {
      if (!para.length) return; var p = el("p");
      para.forEach(function (ln, n) {
        if (n) p.appendChild(doc.createElement("br"));
        if (n === 0 && lede && !host.children.length && !/^\s*(\*\*|__)/.test(ln)) {   // the lead line of a long agent message (not when it opens with bold)
          var cut = para.length === 1 ? sentenceEnd(ln) : -1, first = cut > 0 && cut < ln.length - 1 ? ln.slice(0, cut) : ln, rest = first === ln ? "" : ln.slice(cut);
          var sp = el("span", "lede"); inline(sp, first); p.appendChild(sp); if (rest) inline(p, rest);
        } else inline(p, ln);
      });
      host.appendChild(p); para = [];
    }
    while (i < lines.length) {
      var ln = lines[i], fence = /^```\s*([A-Za-z0-9_+-]*)\s*$/.exec(ln);
      if (fence) {
        flush(); var code = []; i++;
        while (i < lines.length && !/^```\s*$/.test(lines[i])) { code.push(lines[i]); i++; }
        i++; var pre = el("pre"), c = el("code", null, code.join("\n")); pre.appendChild(c); host.appendChild(pre); continue;
      }
      if (/^\s{0,3}>/.test(ln)) {   // > blockquote: consecutive lines, one paragraph per blank ">" line
        flush(); var bq = el("blockquote"), bp = [];
        var bflush = function () { if (!bp.length) return; var q = el("p"); bp.forEach(function (x, n) { if (n) q.appendChild(doc.createElement("br")); inline(q, x); }); bq.appendChild(q); bp = []; };
        while (i < lines.length && /^\s{0,3}>/.test(lines[i])) { var body = lines[i].replace(/^\s{0,3}>\s?/, ""); if (body.trim()) bp.push(body); else bflush(); i++; }
        bflush(); host.appendChild(bq); continue;
      }
      if (ln.indexOf("|") >= 0 && i + 1 < lines.length && lines[i + 1].indexOf("-") >= 0 && TSEP.test(lines[i + 1]) && lines[i + 1].indexOf("|") >= 0) {   // simple pipe table: header, --- row, body rows
        flush(); var head = cells(ln), tb = el("table"), th = el("thead"), hr = el("tr"); i += 2;
        head.forEach(function (h) { var c = el("th"); inline(c, h); hr.appendChild(c); }); th.appendChild(hr); tb.appendChild(th);
        var tbody = el("tbody");
        while (i < lines.length && lines[i].trim() && lines[i].indexOf("|") >= 0) { var tr = el("tr"); cells(lines[i]).slice(0, head.length).forEach(function (v) { var c = el("td"); inline(c, v); tr.appendChild(c); }); tbody.appendChild(tr); i++; }
        tb.appendChild(tbody); var wrap = el("div", "mtable"); wrap.appendChild(tb); host.appendChild(wrap); continue;
      }
      var li = /^\s{0,3}([-*\u2022]|\d+[.)])\s+(.*)$/.exec(ln);
      if (li) {
        flush(); var ordered = /\d/.test(li[1]), list = el(ordered ? "ol" : "ul");
        while (i < lines.length && (li = /^\s{0,3}([-*\u2022]|\d+[.)])\s+(.*)$/.exec(lines[i]))) { var item = el("li"); inline(item, li[2]); list.appendChild(item); i++; }
        host.appendChild(list); continue;
      }
      var hd = /^(#{1,3})\s+(.*)$/.exec(ln);
      if (hd) { flush(); var h = el("p", "mh"); inline(h, hd[2]); host.appendChild(h); i++; continue; }
      if (!ln.trim()) { flush(); i++; continue; }
      para.push(ln); i++;
    }
    flush();
  }

  // ---------------------------------------------------------------- the minimal <li> a live event becomes (same shape as the template)
  function bubble(m, opts) {
    opts = opts || {};
    var sys = m.kind === "system" || m.kind === "status", li = el("li", "msg" + (m.from === "ayman" ? " me" : "") + (sys ? " sys" : ""));
    if (m.id) li.setAttribute("data-id", m.id);
    li.setAttribute("data-from", m.from || ""); li.setAttribute("data-ts", m.sent_at || ""); li.setAttribute("data-seq", m.seq != null ? m.seq : ""); li.setAttribute("data-kind", m.kind || "");
    var body = el("div", "mbody"), head = el("div", "mhead"), who = el("b", "who", m.from || "");
    who.title = m.from || "";
    head.appendChild(who);
    if (opts.room) head.appendChild(el("span", "mroom", opts.room));
    var tm = el("time", "ts"); tm.setAttribute("datetime", m.sent_at || ""); tm.title = window.Fmt ? window.Fmt.full(m.sent_at) : ""; tm.textContent = window.Fmt ? window.Fmt.time(m.sent_at) : ""; head.appendChild(tm);
    body.appendChild(head);
    if (m.reply_to) { var q = el("div", "quote"); q.appendChild(el("b", null, m.reply_to.from || "")); q.appendChild(doc.createTextNode(" " + (window.Fmt ? window.Fmt.plain(m.reply_to.snippet || "") : m.reply_to.snippet || ""))); body.appendChild(q); }
    if (m.content) body.appendChild(el("div", "mtext", m.content));
    var at = window.Composer && window.Composer.renderAtts(m.attachments); if (at) body.appendChild(at);
    if (m.id && !sys) { var rx = el("div", "reacts"); rx.setAttribute("data-for", m.id); body.appendChild(rx); }
    li.appendChild(body);
    return li;
  }

  // ---------------------------------------------------------------- enhancement of a feed (<ul class="bubbles">)
  function atBottom(ul) { return ul.scrollHeight - ul.scrollTop - ul.clientHeight < 80; }
  // CHAT-SEND-JUMP: every move the code makes is instant. The feeds are `scroll-behavior:smooth` (for the reader's own Jump pill), so a plain
  // `scrollTop = scrollHeight` ANIMATED: a feed that had just been replaced started at the top and visibly scrolled down ("up, then down"),
  // and a row that arrived while an animation ran was measured mid-flight and not followed.
  function toBottom(ul) { ul.style.scrollBehavior = "auto"; ul.scrollTop = ul.scrollHeight; calm(ul); ul.__stick = true; }
  var fresh = [];  // texts just drawn: measured together, once (pass)
  function enhanceOne(ul, li) {
    if (li.__chat) return; li.__chat = true;
    if (li.classList.contains("empty")) return;
    var body = li.querySelector(".mbody"); if (!body) return;
    var sys = li.classList.contains("sys"), from = li.getAttribute("data-from") || "";
    var d = when(li), tm = li.querySelector("time.ts");
    if (d && tm) { tm.textContent = clock(d); tm.title = window.Fmt ? window.Fmt.full(d) : ""; }
    var txt = li.querySelector(".mtext");
    if (txt) {
      var raw = txt.textContent; txt.__raw = raw;
      var agent = from && from !== "ayman" && !sys && !/^(system|status)$/.test(li.getAttribute("data-kind") || "");
      render(txt, raw, { lede: agent && (raw.split("\n").length >= 3 || raw.length > 300) });
    }
    if (sys) return;
    // avatar (first line of a group only; CSS hides it on continuation lines)
    var av = el("span", "av", initials(from)); av.setAttribute("aria-hidden", "true"); av.style.setProperty("--h", hue(from)); li.insertBefore(av, body);
    if (txt) fresh.push(txt);
    // actions: react, reply, copy; id only here (hover/focus), copyable
    var id = li.getAttribute("data-id"), bar = el("div", "mact"); bar.setAttribute("role", "toolbar"); bar.setAttribute("aria-label", "Message actions");
    if (id && doc.getElementById("picker")) { var r = el("button", "act", "☺"); r.type = "button"; r.setAttribute("data-pick", id); r.title = "React"; r.setAttribute("aria-label", "Add a reaction"); bar.appendChild(r); }
    if (id && ul.hasAttribute("data-can-reply")) { var rp = el("button", "act", "↩"); rp.type = "button"; rp.setAttribute("data-reply", id); rp.setAttribute("data-from", from); rp.title = "Reply"; rp.setAttribute("aria-label", "Reply to " + from); bar.appendChild(rp); }
    var cp = el("button", "act", "⧉"); cp.type = "button"; cp.title = "Copy text"; cp.setAttribute("aria-label", "Copy the message text");
    cp.addEventListener("click", function () { copy(txt ? (txt.__raw || txt.textContent) : "", cp); }); bar.appendChild(cp);
    if (id) { var ib = el("button", "act mid", "#" + (li.getAttribute("data-seq") || id.slice(-6))); ib.type = "button"; ib.title = "Copy the message id: " + id; ib.setAttribute("aria-label", "Copy the message id"); ib.addEventListener("click", function () { copy(id, ib); }); bar.appendChild(ib); }
    li.appendChild(bar);
  }
  function copy(text, btn) {
    function done(ok) { var t = btn.textContent; btn.textContent = ok ? "✓" : "!"; setTimeout(function () { btn.textContent = t; }, 900); }
    if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); }); return; }
    var ta = el("textarea"); ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0"; doc.body.appendChild(ta); ta.select();
    var ok = false; try { ok = doc.execCommand("copy"); } catch (x) { /* none */ } doc.body.removeChild(ta); done(ok);
  }
  // grouping + day separators are recomputed over the whole list (cheap: <= 200 rows)
  function relayout(ul) {
    var prev = null, prevDay = "";
    Array.prototype.forEach.call(ul.children, function (li) {
      if (li.classList.contains("daysep") && !li.classList.contains("newdiv")) { li.remove(); return; }
    });
    Array.prototype.forEach.call(ul.querySelectorAll(":scope > li.msg"), function (li) {
      var d = when(li), day = d ? dayKey(d) : "";
      if (day && day !== prevDay) { var sep = el("li", "daysep", dayLabel(d)); sep.setAttribute("role", "separator"); ul.insertBefore(sep, li); prevDay = day; prev = null; }
      var sys = li.classList.contains("sys"), from = li.getAttribute("data-from");
      var cont = !!(prev && !sys && !prev.classList.contains("sys") && d && when(prev) && from === prev.getAttribute("data-from") && d - when(prev) < GROUP_MS && !li.querySelector(".quote"));
      li.classList.toggle("cont", cont);
      prev = li;
    });
  }
  function jumpPill(ul) {
    var host = ul.parentNode, pill = host.querySelector(".jump"); if (pill) return pill;
    pill = el("button", "jump", "↓ Jump to latest"); pill.type = "button"; pill.hidden = true; pill.addEventListener("click", function () {
      if (ul.hasAttribute("data-past")) { ul.dispatchEvent(new CustomEvent("chat:latest", { bubbles: true })); return; }
      ul.scrollTop = ul.scrollHeight; pill.hidden = true; pill.__n = 0;
    });
    host.style.position = host.style.position || "relative"; ul.insertAdjacentElement("afterend", pill);
    ul.addEventListener("scroll", function () { ul.__stick = atBottom(ul); if (ul.__stick && !ul.hasAttribute("data-past")) { pill.hidden = true; pill.__n = 0; } }, { passive: true });
    return pill;
  }
  function enhance(ul) {
    if (!ul || ul.__chatLive) { if (ul) pass(ul, false); return; }
    ul.__chatLive = true; ul.classList.add("chat-feed");
    var pill = jumpPill(ul), first = true;
    pass(ul, false);
    // newly appended rows (live events, the composer's own send): enhance, regroup, follow only when at the bottom
    new MutationObserver(function (muts) {
      // was the reader at the bottom BEFORE this row was added? (measured now, the new row has already pushed the bottom away: a tall
      // message would always read "scrolled up"); ul.__stick is kept by the scroll listener and by toBottom
      var added = false, stick = ul.__stick !== false;
      muts.forEach(function (mu) { Array.prototype.forEach.call(mu.addedNodes, function (n) { if (n.nodeType === 1 && n.matches("li.msg")) added = true; }); });
      if (!added || ul.__quiet) { ul.__quiet = false; return; }  // rows put in by Chat.insert: already drawn, and nothing moves
      var mine = ul.lastElementChild && ul.lastElementChild.classList.contains("me");
      pass(ul, true);
      if (stick || mine) toBottom(ul); else { pill.__n = (pill.__n || 0) + 1; pill.textContent = "↓ " + pill.__n + " new · Jump to latest"; pill.hidden = false; }
    }).observe(ul, { childList: true });
    place(ul); first = false;
  }
  // an empty style="" would be copied by htmx to the next feed, and the browser reports that as a blocked inline style
  function calm(ul) { ul.style.scrollBehavior = ""; if (!ul.getAttribute("style")) ul.removeAttribute("style"); }
  // where a conversation opens: at the message that was looked for, at the first new one if it would be out of sight above, else at the end
  function place(ul) {
    var at = ul.getAttribute("data-at"), li = at && ul.querySelector(':scope > li[data-id="' + at + '"]'), nd = ul.querySelector(":scope > .newdiv"), pill = jumpPill(ul);
    toBottom(ul);
    var top = ul.getBoundingClientRect().top;
    function up(by) { ul.style.scrollBehavior = "auto"; ul.scrollTop += by; calm(ul); }
    if (li) { up(li.getBoundingClientRect().top - top - Math.max(20, (ul.clientHeight - li.offsetHeight) / 2)); li.classList.add("found"); }
    else if (nd && nd.getBoundingClientRect().top < top) up(nd.getBoundingClientRect().top - top - 8);
    ul.__stick = atBottom(ul) && !ul.hasAttribute("data-past");
    pill.hidden = ul.__stick; if (!pill.hidden) pill.textContent = "\u2193 Jump to latest";
    // opening this near the top fetches the earlier messages at once: the feed stays out of sight until they are in
    if (ul.scrollTop < 300 && ul.querySelector(':scope > li[data-more="before"]')) ul.classList.add("settling");
  }
  // change the feed without moving what the reader looks at
  function keep(ul, change) {
    var top = ul.getBoundingClientRect().top, seen = null, y = 0;
    Array.prototype.some.call(ul.querySelectorAll(":scope > li.msg"), function (li) { var r = li.getBoundingClientRect(); if (r.bottom > top) { seen = li; y = r.top; return true; } return false; });
    change();
    if (seen && seen.isConnected) { ul.style.scrollBehavior = "auto"; ul.scrollTop += seen.getBoundingClientRect().top - y; calm(ul); }
    ul.__stick = atBottom(ul) && !ul.hasAttribute("data-past");
  }
  function insert(ul, rows, before) {
    if (!rows.length) return;
    keep(ul, function () { ul.__quiet = true; rows.forEach(function (li) { ul.insertBefore(li, before); }); pass(ul); });
    ul.classList.remove("settling");
  }
  // a page left open for days does not grow for ever: the oldest rows go while the reader is at the end, and can be fetched again
  function trim(ul) {
    var rows = ul.querySelectorAll(":scope > li.msg"), n = rows.length - 300; if (n < 50 || !atBottom(ul)) return;
    for (var i = 0; i < n; i++) rows[i].remove();
    if (ul.id === "feed" && !ul.querySelector(':scope > li[data-more="before"]')) {
      var li = el("li", "more-li"), b = el("button", "more-b", "Earlier messages"); li.setAttribute("data-more", "before"); b.type = "button"; li.appendChild(b); ul.insertBefore(li, ul.firstChild);
    }
  }
  function pass(ul) {
    Array.prototype.forEach.call(ul.querySelectorAll(":scope > li.msg"), function (li) { enhanceOne(ul, li); });
    // a message shows whole; only a really long one gets its own scroll (chat.css, .mtext.long)
    fresh.splice(0).filter(function (t) { return t.scrollHeight > LONG_PX; }).forEach(function (t) { t.classList.add("long"); });
    relayout(ul);
    holdReceipts(ul);
  }
  // receipts.js adds a line under Ayman's own messages a moment after the rows are drawn: its room is held until then
  function holdReceipts(ul) {
    if (ul.hasAttribute("data-rcpts") || !ul.matches("[data-room]:not(.lib-feed)")) return;
    Array.prototype.slice.call(ul.querySelectorAll(":scope > li.msg.me[data-id]")).slice(-30).forEach(function (li) {
      var body = li.querySelector(".mbody"); if (body && !body.querySelector(".rcpt-room, .rcpt")) body.appendChild(el("div", "rcpt-room"));
    });
  }
  function scan(root) { Array.prototype.forEach.call((root || doc).querySelectorAll("ul.bubbles[data-chat]"), enhance); }
  doc.addEventListener("DOMContentLoaded", function () { scan(); });
  if (doc.readyState !== "loading") scan();
  // CHAT-SEND-JUMP: a panel that is swapped whole (the team Messages panel returns the whole panel after a send) used to put a NEW feed at
  // scrollTop 0 that then scrolled down, and could move the page. The feed of the same conversation is therefore KEPT: its element goes
  // back into the fresh panel (scroll position, observer, pill and receipts stay), and only the rows it does not have yet are appended,
  // which the feed's own observer follows (your own send always to the bottom, instantly). A different conversation starts at the bottom.
  var kept = new WeakMap();
  doc.addEventListener("htmx:beforeSwap", function (e) {
    var host = e.detail && e.detail.target, feed = host && host.querySelector ? host.querySelector("ul.bubbles[data-chat]") : null;
    // one nobody sees has no place to keep: on the phone the newest chat stands behind the list, and a tap on it opens it at its end
    if (!feed || !feed.clientHeight) return;
    kept.set(host, { feed: feed, room: feed.getAttribute("data-room"), pill: host.querySelector(".jump"), y: window.scrollY, top: feed.scrollTop, stick: feed.__stick !== false && atBottom(feed) });
    host.style.minHeight = host.offsetHeight + "px";
  });
  doc.addEventListener("htmx:afterSwap", function (e) {
    var host = e.detail && e.detail.target, k = host && kept.get(host);
    if (k) {
      var fresh = host.querySelector("ul.bubbles[data-chat]");
      if (fresh && fresh !== k.feed && fresh.getAttribute("data-room") === k.room && !fresh.hasAttribute("data-at") && !k.feed.hasAttribute("data-past")) {
        var have = {};
        Array.prototype.forEach.call(k.feed.querySelectorAll(":scope > li[data-id]"), function (li) { have[li.getAttribute("data-id")] = true; });
        var add = Array.prototype.filter.call(fresh.querySelectorAll(":scope > li.msg[data-id]"), function (li) { return !have[li.getAttribute("data-id")]; });
        fresh.replaceWith(k.feed);   // an element that was out of the page forgets its scroll position: put it back, instantly
        k.feed.style.scrollBehavior = "auto"; k.feed.scrollTop = k.top; calm(k.feed); k.feed.__stick = k.stick;
        if (k.pill) k.feed.insertAdjacentElement("afterend", k.pill);
        var empty = k.feed.querySelector(":scope > li.empty"); if (empty && add.length) empty.remove();
        add.forEach(function (li) { k.feed.appendChild(li); });
      }
      kept.delete(host);
      window.scrollTo({ top: k.y, behavior: "instant" });
      // an emptied style="" is taken off, as calm() does for the feed: htmx copies it onto the next panel of the same id (Back)
      requestAnimationFrame(function () { host.style.minHeight = ""; if (!host.getAttribute("style")) host.removeAttribute("style"); });
    }
    scan(e.target && e.target.parentNode ? e.target.parentNode : doc);
  });
  // touch: a tap on a message shows its buttons (react, reply, copy), the next tap puts them away
  doc.addEventListener("click", function (e) {
    var li = e.target.closest && e.target.closest("ul.bubbles li.msg"); if (e.target.closest && e.target.closest("a,button,summary,input,textarea,.picker")) return;
    var was = li && li.classList.contains("acts");
    Array.prototype.forEach.call(doc.querySelectorAll("ul.bubbles li.msg.acts"), function (o) { o.classList.remove("acts"); });
    if (li && !was && !String(window.getSelection && window.getSelection()) && window.matchMedia("(hover:none), (max-width:800px)").matches) li.classList.add("acts");
  });
  window.Chat = { place: place, keep: keep, insert: insert, trim: trim, bottom: toBottom, bubble: bubble, enhance: enhance, scan: scan, render: render, idKind: idKind };
})();
