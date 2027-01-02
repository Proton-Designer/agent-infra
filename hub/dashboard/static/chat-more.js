/* NIGHT-7, item 3: what the Chat tab was missing. Earlier (and later) messages of a conversation, as far back as it goes; the search box
   also finds what was said; a half-written message shows in the list; and on a phone the conversation fits above the keyboard.
   Rows and hits are drawn by the hub's own templates (escaped there); anything put in here goes through textContent. */
(function () {
  "use strict";
  var doc = document, win = window, root = doc.getElementById("chat"), list = doc.getElementById("rooms"), pane = doc.getElementById("cpane");
  if (!root || !list || !pane || !win.Live || !win.Chat) return;
  function $(s, r) { return (r || doc).querySelector(s); }
  function $$(s, r) { return Array.prototype.slice.call((r || doc).querySelectorAll(s)); }
  function feed() { return doc.getElementById("feed"); }

  // ---------------------------------------------------------------- earlier and later messages
  function more(ul, side) {
    var li = $(':scope > li[data-more="' + side + '"]', ul); if (!li || li.__busy) return;
    var rows = $$(":scope > li.msg[data-seq]", ul), edge = side === "before" ? rows[0] : rows[rows.length - 1]; if (!edge) return;
    var b = $("button", li), said = side === "before" ? "Earlier messages" : "Later messages"; li.__busy = true; b.textContent = "Loading\u2026";
    win.Live.page("/dashboard/chat/more/" + encodeURIComponent(ul.getAttribute("data-room")) + "?" + side + "=" + edge.getAttribute("data-seq")).then(function (page) {
      ul.removeAttribute("data-settling");  // however it ended: the rows below go in before anything is painted
      li.__busy = false; b.textContent = said;
      var got = page && $("ul.more", page); if (!got) { li.__failed = true; b.textContent = "Could not load. Try again"; return; }
      li.__failed = false;
      if (!ul.isConnected) return;
      var fresh = $$("li.msg", got).filter(function (x) { return !$(':scope > li[data-id="' + x.getAttribute("data-id") + '"]', ul); }).map(function (x) { return doc.importNode(x, true); });
      var end = got.getAttribute(side === "before" ? "data-older" : "data-newer") !== "1";
      win.Chat.insert(ul, fresh, side === "before" ? li.nextSibling : li);
      if (win.htmx) fresh.forEach(function (x) { win.htmx.process(x); });
      if (end) { win.Chat.keep(ul, function () { li.remove(); }); if (side === "after") ul.removeAttribute("data-past"); }  // the newest are here: it is live again
    });
  }
  // a conversation opened near its top fetches the earlier messages at once and shows when they are in. Whoever hides it
  // also asks: a feed that did not scroll fires no scroll event, and one behind the phone's list has no height
  pane.addEventListener("chat:placed", function (e) {
    var ul = e.target; if (ul.id !== "feed" || !ul.clientHeight || ul.scrollTop >= 300) return;
    var li = $(':scope > li[data-more="before"]', ul); if (!li || li.__busy || li.__failed) return;
    ul.setAttribute("data-settling", ""); more(ul, "before");
    if (!li.__busy) ul.removeAttribute("data-settling");  // nothing to ask with
  });
  pane.addEventListener("click", function (e) { var b = e.target.closest && e.target.closest(".more-b"); if (b) { b.parentNode.__failed = false; more(feed(), b.parentNode.getAttribute("data-more")); } });
  pane.addEventListener("scroll", function (e) {  // reading up fetches the next stretch before the top is reached
    var ul = e.target; if (!ul || ul.id !== "feed") return;
    ["before", "after"].forEach(function (side) {
      var li = $(':scope > li[data-more="' + side + '"]', ul); if (!li || li.__failed) return;
      if (side === "before" ? ul.scrollTop < 300 : ul.scrollHeight - ul.scrollTop - ul.clientHeight < 300) more(ul, side);
    });
  }, true);
  // a conversation opened at an old message is not the live end of it: the newest are one press away
  function latest() {
    var ul = feed(); if (!ul || !win.htmx) return; var id = ul.getAttribute("data-room");
    win.htmx.ajax("GET", "/dashboard/chat/pane/" + encodeURIComponent(id), { target: "#cpane", swap: "innerHTML" });
    if (/[?&]m=/.test(win.location.search)) history.replaceState(history.state, "", "/dashboard/channels/" + encodeURIComponent(id));
  }
  doc.addEventListener("chat:latest", latest);

  // ---------------------------------------------------------------- the search box finds what was said, too
  var box = doc.getElementById("rl-filter"), hits = doc.getElementById("cl-hits"), timer = 0, asked = "";
  function find() {
    var q = box.value.trim(); if (q === asked) return; asked = q;
    if (q.length < 3) { hits.replaceChildren(); hits.hidden = true; return; }
    win.Live.page("/dashboard/chat/find?q=" + encodeURIComponent(q)).then(function (page) {
      if (asked !== q || !page) return;
      hits.replaceChildren.apply(hits, Array.prototype.map.call(page.body.childNodes, function (n) { return doc.importNode(n, true); }));
      hits.hidden = !$(".ch-row", hits);
      if (win.htmx) win.htmx.process(hits);
      none();
    });
  }
  function none() { var n = $(".rl-none", list); if (n && !hits.hidden) n.hidden = true; }  // "nothing matches" is not true then
  if (box && hits) {
    box.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(find, 250); none(); });
    box.addEventListener("keydown", function (e) { if (e.key === "Escape") { asked = ""; hits.replaceChildren(); hits.hidden = true; } });
    list.addEventListener("rl:rows", none);
  }

  // ---------------------------------------------------------------- a half-written message shows in the list
  function drafts() {
    var box = doc.querySelector("#post-form textarea"), typing = !!box && doc.activeElement === box;
    $$(".crow[data-id]", list).forEach(function (row) {
      var text = win.Composer ? win.Composer.draft(row.getAttribute("data-id")) : "", prev = $(".cprev", row), d = $(".cdraft", row);
      // not while its words are being typed in front of him; on the phone's list or after a reload they are out of sight
      if (typing && row.classList.contains("active")) text = "";
      if (!text) { if (d) d.remove(); row.classList.remove("has-draft"); return; }
      if (!d) { d = doc.createElement("span"); d.className = "cdraft"; prev.insertAdjacentElement("afterend", d); }
      d.textContent = "Not sent: " + text.replace(/\s+/g, " ").slice(0, 80); row.classList.add("has-draft");
    });
  }
  drafts(); list.addEventListener("rl:rows", drafts);
  doc.addEventListener("draft:changed", drafts);
  ["focusin", "focusout"].forEach(function (on) { doc.addEventListener(on, function (e) { if (e.target.matches && e.target.matches("#post-form textarea")) setTimeout(drafts, 0); }); });
  doc.body.addEventListener("htmx:afterSettle", function (e) { if (e.target && e.target.id === "cpane") drafts(); });
  doc.addEventListener("click", function (e) { if (e.target.closest && e.target.closest("[data-cp-back]")) setTimeout(drafts, 0); });

  // ---------------------------------------------------------------- phone: the conversation fits above the keyboard
  var vv = win.visualViewport, page = doc.documentElement;
  function fit() {
    var up = win.matchMedia("(hover:none)").matches && win.innerHeight - vv.height > 140 && !!(doc.activeElement && doc.activeElement.closest && doc.activeElement.closest("#cpane"));
    var ul = feed(), stick = ul && ul.scrollHeight - ul.scrollTop - ul.clientHeight < 80;
    page.classList.toggle("kb-up", up);
    if (up) { page.style.setProperty("--vvh", vv.height + "px"); page.style.setProperty("--vvt", vv.offsetTop + "px"); }
    if (stick) win.Chat.bottom(ul);
  }
  if (vv) { vv.addEventListener("resize", fit); vv.addEventListener("scroll", fit); doc.addEventListener("hub:leave", function () { page.classList.remove("kb-up"); }); }
})();
