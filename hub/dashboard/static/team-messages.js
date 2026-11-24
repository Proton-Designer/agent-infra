/* Team Messages panel, live (TASK-165): the dashboard SSE stream, filtered to the open thread. Content is untrusted: textContent only.
   Messages from other members, or in the team room, light the unread dot on their pill instead of interrupting the thread. */
(function () {
  "use strict";
  var doc = document, es = null;
  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function add(feed, m) {
    if (feed.querySelector("[data-id='" + m.id + "']")) return;
    var empty = feed.querySelector(".empty"); if (empty) empty.remove();
    var li = el("li", m.from === "ayman" ? "me" : (m.kind === "system" || m.kind === "status" ? "sys" : "")); li.setAttribute("data-id", m.id);
    var meta = el("div", "meta"); meta.appendChild(el("span", "who", m.from)); meta.appendChild(doc.createTextNode(" · " + String(m.sent_at || "").slice(11, 16) + "Z")); meta.title = m.sent_at || ""; li.appendChild(meta);
    if (m.content) li.appendChild(el("div", null, m.content));
    var a = window.Composer && window.Composer.renderAtts(m.attachments); if (a) li.appendChild(a);
    feed.appendChild(li); while (feed.children.length > 200) feed.removeChild(feed.firstChild);
    feed.scrollTop = feed.scrollHeight;
  }
  function dot(panel, key) {
    var d = panel.querySelector('[data-unread-for="' + key + '"]'); if (!d) return;
    d.textContent = String((parseInt(d.textContent, 10) || 0) + 1); d.hidden = false;
  }
  function connect() {
    var panel = doc.querySelector(".msgp"); if (!panel || !window.EventSource) return;
    var feed = panel.querySelector("#msgfeed"), state = panel.querySelector("[data-live]");
    feed.scrollTop = feed.scrollHeight;
    if (es) es.close();
    es = new EventSource("/dashboard/stream");
    es.addEventListener("hello", function () { if (state) state.textContent = "live"; });
    es.addEventListener("message", function (e) {
      var m; try { m = JSON.parse(e.data); } catch (x) { return; }
      var cur = panel.querySelector("#msgfeed"); if (!cur) return;
      if (m.room_id === cur.getAttribute("data-room")) { add(cur, m); return; }
      if (m.from === "ayman") return;
      if (m.room_id === panel.getAttribute("data-team-room")) dot(panel, "room");
      else if (panel.querySelector('.msgp-pill[data-with="' + m.from + '"]')) dot(panel, m.from);  // a DM to ayman from a member
    });
    es.addEventListener("lagging", function () { if (state) state.textContent = "lagging: reload the page"; es.close(); });
    es.onerror = function () { if (state) state.textContent = "reconnecting…"; };
  }
  doc.body.addEventListener("htmx:afterSwap", function (e) {
    if (e.target && e.target.id === "msgs") { connect(); var ta = e.target.querySelector("textarea"); if (ta && e.detail.requestConfig && e.detail.requestConfig.verb === "post") ta.focus(); }
  });
})();
