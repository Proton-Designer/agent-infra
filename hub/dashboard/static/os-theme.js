// Runs before first paint (blocking, external: the CSP forbids inline script): applies the saved theme.
(function () {
  try {
    var t = localStorage.getItem("os-theme");
    if (t === "light" || t === "dark") {
      document.documentElement.setAttribute("data-theme", t);
      var scheme = document.querySelector("meta[name=color-scheme]"), bar = document.querySelector("meta[name=theme-color]");
      if (scheme) scheme.setAttribute("content", t);
      if (bar) bar.setAttribute("content", t === "light" ? "#f5f6fa" : "#0b0d12");
    }
  } catch (e) {}
})();
