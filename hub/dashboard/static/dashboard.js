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

// Task board: drag a submitted task card onto an idle agent -> POST (htmx adds HX-Request; the
// cookie is SameSite=Strict). Ids come from data attributes the server rendered (autoescaped);
// no task text is ever read from the DOM or written with innerHTML.
(function () {
  var board = document.getElementById("board");
  if (!board || !window.htmx) return;
  var dragged = null;
  // the poll must not swap the board while a card is being dragged (htmx trigger filters are eval, which is off)
  document.body.addEventListener("htmx:beforeRequest", function (e) {
    if (dragged && e.detail.elt === board) e.preventDefault();
  });
  board.addEventListener("dragstart", function (e) {
    var card = e.target.closest && e.target.closest(".card[draggable=true]");
    if (!card) return;
    dragged = card.getAttribute("data-task");
    card.classList.add("dragging");
    e.dataTransfer.setData("text/plain", dragged);
    e.dataTransfer.effectAllowed = "move";
  });
  board.addEventListener("dragend", function (e) {
    dragged = null;
    var d = board.querySelector(".dragging");
    if (d) d.classList.remove("dragging");
  });
  board.addEventListener("dragover", function (e) {
    var t = e.target.closest && e.target.closest(".target");
    if (t && dragged) { e.preventDefault(); t.classList.add("over"); }
  });
  board.addEventListener("dragleave", function (e) {
    var t = e.target.closest && e.target.closest(".target");
    if (t) t.classList.remove("over");
  });
  board.addEventListener("drop", function (e) {
    var t = e.target.closest && e.target.closest(".target");
    if (!t || !dragged) return;
    e.preventDefault();
    var task = dragged, agent = t.getAttribute("data-agent");
    dragged = null;
    if (!window.confirm("Assign this task to " + agent + "? They get a DM and a wake.")) return;
    htmx.ajax("POST", "/dashboard/tasks/" + encodeURIComponent(task) + "/assign",
      { target: "#board", swap: "innerHTML", values: { agent_id: agent } });
  });
})();
