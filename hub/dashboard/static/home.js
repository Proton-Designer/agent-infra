/* Home (TASK-171): clear the command bar after a successful send, and keep its reply panel in step with the SSE-driven refresh. */
(function () {
  "use strict";
  var doc = document;
  doc.body.addEventListener("htmx:afterRequest", function (e) {
    var f = e.target;
    if (!f || f.id !== "hm-cmd" || !e.detail.successful) return;
    var ta = f.querySelector("textarea"), ok = !doc.querySelector("#hm-reply .hm-reply.err");
    if (ta && ok) { ta.value = ""; ta.dispatchEvent(new Event("input", { bubbles: true })); ta.focus(); }
  });
})();

/* NEEDS-YOU: the sort choice (remembered per viewer), no refresh under an open row, and "View" opens the System panel. */
(function () {
  "use strict";
  var doc = document, KEY = "needsSort";
  function saved() { try { return localStorage.getItem(KEY) === "oldest" ? "oldest" : "team"; } catch (e) { return "team"; } }
  function apply() {
    var card = doc.getElementById("needs");
    if (!card) return;
    var flat = card.querySelector(".ny-flat"), mode = saved();
    card.querySelectorAll("[data-ny-sort]").forEach(function (b) { b.setAttribute("aria-pressed", String(b.dataset.nySort === mode)); });
    if (!flat || mode !== "oldest") return;
    var rows = Array.prototype.slice.call(card.querySelectorAll(".ny-groups .ny-it"));
    if (!rows.length) return;
    rows.sort(function (a, b) { return (a.dataset.since || "9").localeCompare(b.dataset.since || "9"); });
    rows.forEach(function (r) { flat.appendChild(r); });
    card.classList.add("oldest");
  }
  doc.addEventListener("click", function (e) {
    var s = e.target.closest && e.target.closest("[data-ny-sort]");
    if (s) {
      try { localStorage.setItem(KEY, s.dataset.nySort); } catch (err) { /* the choice is only a convenience */ }
      if (s.dataset.nySort !== "team") apply();
      var region = doc.getElementById("hm-cards-region");
      if (s.dataset.nySort === "team" && region && window.htmx) window.htmx.trigger(region, "refresh");
      return;
    }
    var v = e.target.closest && e.target.closest("[data-ny-system]"), pill = doc.querySelector("details.sys-pill");
    if (v && pill) { e.preventDefault(); e.stopPropagation(); pill.open = true; pill.scrollIntoView({ block: "nearest" }); }
  }, true);
  /* a timed or pushed refresh would drop what he is typing in an open row: it waits until the row is closed */
  doc.addEventListener("htmx:beforeRequest", function (e) {
    var el = e.target;
    if (el && el.id === "hm-cards-region" && el.querySelector(".ny-it[open]")) e.preventDefault();
  });
  doc.addEventListener("htmx:afterSettle", apply);
  apply();
})();
