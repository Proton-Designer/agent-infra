// Runs before first paint (blocking, external: the CSP forbids inline script): applies the saved theme.
(function () {
  try {
    var t = localStorage.getItem("os-theme");
    if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
  } catch (e) {}
})();
