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
      var why = f.elements.purpose && f.elements.purpose.closest("label");
      if (why && why.firstChild) why.firstChild.textContent = "What is this agent for? ";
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

/* Item 31: one press repairs; the answer is said on the row. */
(function () {
  "use strict";
  document.addEventListener("click", function (e) {
    var b = e.target.closest ? e.target.closest("[data-repair]") : null;
    if (!b) return;
    var said = b.closest(".rp-row").querySelector("[data-rp-said]");
    function say(t, bad) { said.textContent = t; said.className = (bad ? "err" : "muted") + " small"; said.hidden = false; }
    b.disabled = true; say("Asking…");
    fetch(b.getAttribute("data-repair"), { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true" } })
      .then(function (r) { return r.text().then(function (h) { return [r.ok, h]; }); })
      .then(function (x) {
        if (x[0]) { say("Asked: the machine is starting it. Reload in a minute."); return; }
        say((new DOMParser().parseFromString(x[1], "text/html").body.textContent || "").trim() || "The hub refused.", true);
        b.disabled = false;
      })
      .catch(function () { say("The request did not reach the hub. Try again.", true); b.disabled = false; });
  });
})();
