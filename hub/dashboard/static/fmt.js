/* The one time formatter for the console (TASK-172): 12-hour local time ("1:29 PM") and short dates ("Nov 24", "Yesterday").
   Server-rendered text uses the Jinja filters t12/d12/w12 (hub/console/timefmt.py); everything the browser draws, and every ISO
   <time datetime> or title tooltip the server left, goes through here, in the viewer's own time zone. */
(function () {
  "use strict";
  var doc = document, ISO = /^\d{4}-\d\d-\d\d[T ]\d\d:\d\d/;
  var TIME = new Intl.DateTimeFormat("en-US", { hour: "numeric", minute: "2-digit", hour12: true });
  var MD = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric" });
  var MDY = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric" });
  function clean(s) { return s.replace(/[  ]/g, " "); }  // ICU may use a narrow no-break space before AM/PM
  function dkey(d) { return d.getFullYear() * 10000 + d.getMonth() * 100 + d.getDate(); }
  function parse(v) { if (v instanceof Date) return v; var d = new Date(v); return isNaN(d.getTime()) ? null : d; }
  var F = {};
  F.time = function (v) { var d = parse(v); return d ? clean(TIME.format(d)) : ""; };
  F.date = function (v) {  // "Today" / "Yesterday" / "Nov 24" (+ year when not this year)
    var d = parse(v); if (!d) return ""; var now = new Date(), y = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    if (dkey(d) === dkey(now)) return "Today"; if (dkey(d) === dkey(y)) return "Yesterday";
    return clean((d.getFullYear() === now.getFullYear() ? MD : MDY).format(d));
  };
  F.when = function (v) {  // "1:29 PM" today, "Yesterday 1:29 PM", "Nov 24, 1:29 PM"
    var d = parse(v); if (!d) return ""; var day = F.date(d);
    return day === "Today" ? F.time(d) : day === "Yesterday" ? "Yesterday " + F.time(d) : day + ", " + F.time(d);
  };
  F.full = function (v) { var d = parse(v); return d ? clean(MDY.format(d)) + ", " + F.time(d) : ""; };  // tooltips
  // every <time datetime> and every ISO tooltip under `root` (chat rows are drawn by chat.js with the same helpers)
  F.fix = function (root) {
    var scope = root && root.querySelectorAll ? root : doc;
    Array.prototype.forEach.call(scope.querySelectorAll("time[datetime]"), function (t) {
      if (t.closest("li.msg") || t.hasAttribute("data-raw")) return;
      var iso = t.getAttribute("datetime"); if (!ISO.test(iso || "")) return; t.textContent = F.when(iso); t.title = F.full(iso);
    });
    Array.prototype.forEach.call(scope.querySelectorAll("[title]"), function (e) {
      var tt = e.getAttribute("title"); if (ISO.test(tt || "") && tt.length < 40) e.setAttribute("title", F.full(tt));
    });
  };
  window.Fmt = F;
  doc.addEventListener("DOMContentLoaded", function () { F.fix(doc); });
  if (doc.readyState !== "loading") F.fix(doc);
  doc.addEventListener("htmx:afterSwap", function (e) { F.fix(e.target || doc); });
})();
