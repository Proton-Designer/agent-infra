/* Team Messages panel, live (TASK-165): the dashboard SSE stream, filtered to the open thread. Content is untrusted: textContent only.
   Messages from other members, or in the team room, bump their unread count in the chat picker instead of interrupting the thread. */
(function () {
  "use strict";
  var doc = document, es = null;
  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function add(feed, m) {
    if (feed.querySelector("[data-id='" + m.id + "']")) return;
    var empty = feed.querySelector(".empty"); if (empty) empty.remove();
    var li = window.Chat.bubble(m); feed.appendChild(li);  // chat.js enhances it (grouping, markdown, actions) and follows only when at the bottom
    while (feed.querySelectorAll(":scope > li.msg").length > 200) { var f = feed.querySelector(":scope > li.msg"); if (f) f.remove(); else break; }
  }
  function dot(panel, key) {  // bump that chat's count in the picker and the "unread elsewhere" badge on the button
    var d = panel.querySelector('[data-unread-for="' + key + '"]'); if (!d || d.closest(".on")) return;
    d.textContent = String((parseInt(d.textContent, 10) || 0) + 1); d.hidden = false;
    var t = panel.querySelector("[data-unread-total]"); if (t) { t.textContent = String((parseInt(t.textContent, 10) || 0) + 1); t.hidden = false; }
  }
  doc.addEventListener("click", function (e) {  // close the chat picker on an outside click or after choosing
    doc.querySelectorAll("details[data-picker][open]").forEach(function (d) { if (!d.contains(e.target) || e.target.closest(".msgp-opt")) d.open = false; });
  });
  doc.addEventListener("keydown", function (e) {
    if (e.key === "Escape") doc.querySelectorAll("details[data-picker][open]").forEach(function (d) { d.open = false; var s = d.querySelector("summary"); if (s) s.focus(); });
  });
  // fetching a thread marks it read, so a catch-up waits until the reader has it on screen: never a hidden tab or a panel scrolled away
  var missed = false;
  function seen(el) {
    if (doc.hidden || !el.getClientRects().length) return false;
    var r = el.getBoundingClientRect(); return r.bottom > 0 && r.top < window.innerHeight;
  }
  function catchUp() {  // only the missing rows: the composer and its draft stay
    var panel = doc.querySelector(".msgp"), feed = panel && panel.querySelector("#msgfeed"); if (!feed) return;
    if (!seen(feed)) { missed = true; return; }
    missed = false;
    window.Live.page("/dashboard/fragments/work/teams/" + encodeURIComponent(panel.getAttribute("data-team")) + "/messages?who=" + encodeURIComponent(panel.getAttribute("data-with"))).then(function (page) {
      if (page) window.Live.merge(panel.querySelector("#msgfeed"), page.querySelector("#msgfeed"));
    });
  }
  function later() { if (missed) catchUp(); }
  doc.addEventListener("visibilitychange", later);
  window.addEventListener("resize", later);
  doc.addEventListener("scroll", later, { capture: true, passive: true });
  function connect() {
    var panel = doc.querySelector(".msgp"); if (!panel || !window.Live) return;
    var feed = panel.querySelector("#msgfeed"), state = panel.querySelector("[data-live]");
    if (es) es.close();
    missed = false;  // a fragment just fetched has everything
    es = window.Live.stream("/dashboard/stream", {
      onUp: function () { if (state) state.textContent = "live"; },
      onDown: function () { if (state) state.textContent = "reconnecting…"; },
      onBack: catchUp,
      message: function (e) {
        var m; try { m = JSON.parse(e.data); } catch (x) { return; }
        var cur = panel.querySelector("#msgfeed"); if (!cur) return;
        if (m.room_id === cur.getAttribute("data-room")) { add(cur, m); return; }
        if (m.from === "ayman") return;
        if (m.room_id === panel.getAttribute("data-team-room")) dot(panel, "room");
        else if (panel.querySelector('[data-unread-for="' + m.from + '"]')) dot(panel, m.from);  // a DM to ayman from a member
      }
    });
  }
  doc.body.addEventListener("htmx:afterSwap", function (e) {
    if (e.target && e.target.id === "msgs") { connect(); var ta = e.target.querySelector("textarea"); if (ta && e.detail.requestConfig && e.detail.requestConfig.verb === "post") ta.focus(); }
  });
})();
