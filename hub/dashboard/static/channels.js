// Room live feed: the dashboard SSE stream filtered to this room. Content is untrusted: textContent only.
(function () {
  var feed = document.getElementById("feed");
  var state = document.getElementById("feed-state");
  if (!feed || !window.EventSource) return;
  var room = feed.getAttribute("data-room");
  function add(m) {
    if (m.room_id !== room) return;
    var li = document.createElement("li");
    var meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = "#" + m.seq + " · " + m.from + " · " + m.kind;
    meta.title = m.sent_at;
    var body = document.createElement("div");
    body.textContent = m.content;
    li.appendChild(meta);
    li.appendChild(body);
    var at = window.Composer && window.Composer.renderAtts(m.attachments); if (at) li.appendChild(at);
    feed.appendChild(li);
    while (feed.children.length > 200) feed.removeChild(feed.firstChild);
    feed.scrollTop = feed.scrollHeight;
  }
  var es = new EventSource("/dashboard/stream");
  es.addEventListener("hello", function () { state.textContent = "live"; });
  es.addEventListener("message", function (e) { add(JSON.parse(e.data)); });
  es.addEventListener("lagging", function () { state.textContent = "lagging: reload the page"; es.close(); });
  es.onerror = function () { state.textContent = "reconnecting…"; };
  feed.scrollTop = feed.scrollHeight;
})();
