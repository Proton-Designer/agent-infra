/* An old bookmark of the connections on the first dashboard: the server sends it here, only the browser still knows the `#` part. */
if (location.hash === "#oauth-section") location.replace("/dashboard/security#oauth-section");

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
  var doc = document, KEY = "needsSort", sent = null;
  /* the confirmation line of an action outlives the pushed refresh that the action itself causes */
  function keepSent(card) {
    var line = card.querySelector(".ny-sent:not(.err)"), head = card.querySelector(".ny-head");
    if (line) { if (!line.dataset.kept) sent = { text: line.textContent, until: Date.now() + 8000 }; return; }
    if (!sent || !head || Date.now() > sent.until) return;
    var again = doc.createElement("div");
    again.className = "ny-sent"; again.setAttribute("role", "status"); again.dataset.kept = "1"; again.dataset.qa = "ny-sent"; again.textContent = sent.text;
    head.after(again);
  }
  function saved() { try { return localStorage.getItem(KEY) === "oldest" ? "oldest" : "team"; } catch (e) { return "team"; } }
  function apply() {
    var card = doc.getElementById("needs");
    if (!card) return;
    keepSent(card);
    var flat = card.querySelector(".ny-flat"), mode = saved();
    card.querySelectorAll("[data-ny-sort]").forEach(function (b) { b.setAttribute("aria-pressed", String(b.dataset.nySort === mode)); });
    if (!flat || mode !== "oldest") return;
    var rows = Array.prototype.slice.call(card.querySelectorAll(".ny-groups .ny-it"));
    rows.sort(function (a, b) { return (a.dataset.since || "9").localeCompare(b.dataset.since || "9"); });
    rows.forEach(function (r) { flat.appendChild(r); });
    /* said again even when the rows are already moved: another region's settle can run this before htmx puts back the new card's
       own class (it settles `class` a moment after the swap), which would wipe the view while the rows stay moved */
    if (flat.querySelector(".ny-it")) card.classList.add("oldest");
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
    if (el && el.id === "hm-cards-region" && el.querySelector(".ny-it[open], .ny-notes[open]")) e.preventDefault();
  });
  doc.addEventListener("htmx:beforeSwap", function (e) { /* "this changed since you saw it" comes as 409 with the card as it is now */
    var x = e.detail.xhr, to = e.detail.target;
    if (x && x.status === 409 && to && to.id === "hm-cards") { e.detail.shouldSwap = true; e.detail.isError = false; }
  });
  doc.addEventListener("htmx:beforeSwap", function (e) { /* one already on its way when he opened the row */
    var el = e.detail && e.detail.requestConfig && e.detail.requestConfig.elt;
    if (el && el.id === "hm-cards-region" && el.querySelector(".ny-it[open], .ny-notes[open]")) e.detail.shouldSwap = false;
  });
  /* closing the notices list ends its pause: refresh now, not at the next tick ("toggle" does not bubble) */
  doc.addEventListener("toggle", function (e) {
    var d = e.target, region = doc.getElementById("hm-cards-region");
    if (d.classList && d.classList.contains("ny-notes") && !d.open && region && window.htmx) window.htmx.trigger(region, "refresh");
  }, true);
  doc.addEventListener("htmx:afterSettle", apply);
  apply();
})();
