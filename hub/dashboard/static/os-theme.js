// Runs before first paint (blocking, external: the CSP forbids inline script): applies the saved theme. NIGHT-1 item 23: Light, Dark
// or System. System is the default (nothing saved): the stylesheet follows the Mac by itself, live; only the browser's own bar colour
// has to be told.
(function () {
  var doc = document, dark = window.matchMedia("(prefers-color-scheme: light)");
  function choice() {
    try { var t = localStorage.getItem("os-theme"); if (t === "light" || t === "dark") return t; } catch (e) {}
    return "system";
  }
  function apply() {
    var t = choice(), shown = t !== "system" ? t : (dark.matches ? "light" : "dark");
    if (t === "system") doc.documentElement.removeAttribute("data-theme"); else doc.documentElement.setAttribute("data-theme", t);
    var scheme = doc.querySelector("meta[name=color-scheme]"), bar = doc.querySelector("meta[name=theme-color]");
    if (scheme) scheme.setAttribute("content", t === "system" ? "dark light" : t);
    if (bar) bar.setAttribute("content", shown === "light" ? "#f5f6fa" : "#0b0d12");
    Array.prototype.forEach.call(doc.querySelectorAll("[data-theme-set]"), function (b) {
      b.setAttribute("aria-pressed", b.getAttribute("data-theme-set") === t ? "true" : "false");
    });
    Array.prototype.forEach.call(doc.querySelectorAll("[data-theme-name]"), function (s) { s.textContent = "Theme: " + t.charAt(0).toUpperCase() + t.slice(1); });
  }
  function set(t) {
    try { if (t === "light" || t === "dark") localStorage.setItem("os-theme", t); else localStorage.removeItem("os-theme"); } catch (e) {}
    apply();
  }
  window.HubTheme = { choice: choice, set: set, next: function () { set({ system: "light", light: "dark", dark: "system" }[choice()]); } };
  apply();
  doc.addEventListener("DOMContentLoaded", apply);
  doc.addEventListener("click", function (e) { var b = e.target.closest && e.target.closest("[data-theme-set]"); if (b) set(b.getAttribute("data-theme-set")); });
  if (dark.addEventListener) dark.addEventListener("change", apply);
  window.addEventListener("storage", function (e) { if (e.key === "os-theme") apply(); });  // another tab chose
})();
