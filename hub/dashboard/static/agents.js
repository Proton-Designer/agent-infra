// Agents page: the drawer's Close button (no inline script: CSP is default-src 'self'). Nothing else lives here.
document.addEventListener("click", function (e) {
  var b = e.target.closest ? e.target.closest("[data-close]") : null;
  if (!b) return;
  var el = document.getElementById(b.getAttribute("data-close"));
  if (el) el.replaceChildren();
});

/* Item 31: the "Add" drawer. "One agent" is the New team drawer with a team of one already chosen; a local agent's id follows its name. */
(function () {
  "use strict";
  var solo = false;
  document.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target.closest("[data-drawer]") : null;
    if (t) solo = t.hasAttribute("data-add-solo");
  }, true);
  document.addEventListener("htmx:afterSettle", function () {
    var f = document.getElementById("wiz");
    if (!solo || !f) return;
    solo = false;
    setTimeout(function () {   // after teams.js has set the drawer up
      var one = f.querySelector('[data-preset="0,0"]'), title = f.querySelector(".dr-head h3"), go = f.querySelector("[data-create]");
      if (one) one.click();
      if (title) title.textContent = "New agent";
      if (go) go.textContent = "Create agent";
    }, 0);
  });
  document.addEventListener("input", function (e) {
    var t = e.target; if (!t.form) return;
    if (t.name === "id") { t.setAttribute("data-typed", "1"); return; }
    if (!t.hasAttribute("data-fills-id")) return;
    var id = t.form.elements.id;
    if (id && !id.getAttribute("data-typed")) id.value = t.value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40);
  });
})();
