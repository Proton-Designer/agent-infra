// Live feed via SSE. Message content is untrusted: only ever written with textContent.
(function () {
  var feed = document.getElementById("feed");
  var state = document.getElementById("feed-state");
  if (!feed || !window.EventSource) return;
  function add(m) {
    var li = document.createElement("li");
    var meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = "#" + m.seq + " " + m.sent_at + " · " + m.room + " · " + m.from + " · " + m.kind;
    var body = document.createElement("div");
    body.textContent = m.content;
    li.appendChild(meta);
    li.appendChild(body);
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
