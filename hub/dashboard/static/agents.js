// Agents page: the drawer's Close button (no inline script: CSP is default-src 'self'). Nothing else lives here.
document.addEventListener("click", function (e) {
  var b = e.target.closest ? e.target.closest("[data-close]") : null;
  if (!b) return;
  var el = document.getElementById(b.getAttribute("data-close"));
  if (el) el.replaceChildren();
});
