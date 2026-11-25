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
  function connect() {
    var panel = doc.querySelector(".msgp"); if (!panel || !window.EventSource) return;
    var feed = panel.querySelector("#msgfeed"), state = panel.querySelector("[data-live]");
    if (es) es.close();
    es = new EventSource("/dashboard/stream");
    es.addEventListener("hello", function () { if (state) state.textContent = "live"; });
    es.addEventListener("message", function (e) {
      var m; try { m = JSON.parse(e.data); } catch (x) { return; }
      var cur = panel.querySelector("#msgfeed"); if (!cur) return;
      if (m.room_id === cur.getAttribute("data-room")) { add(cur, m); return; }
      if (m.from === "ayman") return;
      if (m.room_id === panel.getAttribute("data-team-room")) dot(panel, "room");
      else if (panel.querySelector('[data-unread-for="' + m.from + '"]')) dot(panel, m.from);  // a DM to ayman from a member
    });
    es.addEventListener("lagging", function () { if (state) state.textContent = "lagging: reload the page"; es.close(); });
    es.onerror = function () { if (state) state.textContent = "reconnecting…"; };
  }
  doc.body.addEventListener("htmx:afterSwap", function (e) {
    if (e.target && e.target.id === "msgs") { connect(); var ta = e.target.querySelector("textarea"); if (ta && e.detail.requestConfig && e.detail.requestConfig.verb === "post") ta.focus(); }
  });
})();
