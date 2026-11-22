// Work page: drag a submitted task card onto an idle agent -> POST (htmx adds HX-Request; cookie is SameSite=Strict).
// Ids come from data attributes the server rendered (autoescaped); no task text is read from the DOM.
(function () {
  var dragged = null;
  function root() { return document.getElementById("work"); }
  // the 8 s poll must not swap the board mid-drag (htmx trigger filters need eval, which is disabled)
  document.addEventListener("htmx:beforeRequest", function (e) {
    if (e.detail.elt !== root()) return;
    if (dragged) { e.preventDefault(); return; }
    // an open confirm panel (done/dropped) must not be dismissed by the poll
    if (root().querySelector(".confirm")) { e.preventDefault(); return; }
    // do not replace the board under an open select / half-typed field (the poll would reset it)
    var a = document.activeElement;
    if (a && root().contains(a) && /^(SELECT|INPUT|TEXTAREA)$/.test(a.tagName)) e.preventDefault();
  });
  document.addEventListener("dragstart", function (e) {
    var card = e.target.closest && e.target.closest(".card[draggable=true]");
    if (!card) return;
    dragged = card.getAttribute("data-task");
    card.classList.add("dragging");
    e.dataTransfer.setData("text/plain", dragged);
    e.dataTransfer.effectAllowed = "move";
  });
  document.addEventListener("dragend", function () {
    dragged = null;
    var d = document.querySelector(".dragging");
    if (d) d.classList.remove("dragging");
  });
  document.addEventListener("dragover", function (e) {
    var t = e.target.closest && e.target.closest(".target");
    if (t && dragged) { e.preventDefault(); t.classList.add("over"); }
  });
  document.addEventListener("dragleave", function (e) {
    var t = e.target.closest && e.target.closest(".target");
    if (t) t.classList.remove("over");
  });
  document.addEventListener("drop", function (e) {
    var t = e.target.closest && e.target.closest(".target");
    if (!t || !dragged || !root() || !window.htmx) return;
    e.preventDefault();
    var task = dragged, agent = t.getAttribute("data-agent");
    dragged = null;
    if (!window.confirm("Assign this task to " + agent + "? They get a DM and a wake.")) return;
    var q = window.location.search;
    htmx.ajax("POST", "/dashboard/work/tasks/" + encodeURIComponent(task) + "/assign" + q,
      { target: "#work", swap: "outerHTML", values: { agent_id: agent } });
  });
})();
