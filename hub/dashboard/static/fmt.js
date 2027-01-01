/* The one time formatter for the console (TASK-172): 12-hour time ("1:29 PM CT") and short dates ("Nov 24", "Yesterday").
   Server-rendered text uses the Jinja filters t12/d12/w12 (hub/console/timefmt.py); everything the browser draws, and every ISO
   <time datetime> or title tooltip the server left, goes through here, in the hub's zone (<html data-tz>), never the viewer's own. */
(function () {
  "use strict";
  var doc = document, ISO = /^\d{4}-\d\d-\d\d[T ]\d\d:\d\d/;
  var TZ = doc.documentElement.getAttribute("data-tz") || "America/Chicago", CENTRAL = TZ === "America/Chicago" || TZ === "US/Central";
  function fmt(o) { o.timeZone = TZ; return new Intl.DateTimeFormat("en-US", o); }
  var TIME = fmt({ hour: "numeric", minute: "2-digit", hour12: true, timeZoneName: "short" });
  var MD = fmt({ month: "short", day: "numeric" }), MDY = fmt({ month: "short", day: "numeric", year: "numeric" });
  var YMD = fmt({ year: "numeric", month: "numeric", day: "numeric" }), WD = fmt({ weekday: "short" });
  function clean(s) { return s.replace(/[\u202f\u00a0]/g, " "); }  // ICU may use a narrow no-break space before AM/PM
  function ymd(d) { var o = {}; YMD.formatToParts(d).forEach(function (p) { o[p.type] = +p.value; }); return o; }
  function dayNo(d) { var p = ymd(d); return Date.UTC(p.year, p.month - 1, p.day) / 864e5; }  // calendar day in TZ
  function parse(v) { if (v instanceof Date) return v; var d = new Date(v); return isNaN(d.getTime()) ? null : d; }
  var F = {};
  F.time = function (v) {  // CST and CDT both read "CT"
    var d = parse(v); if (!d) return ""; var s = clean(TIME.format(d)); return CENTRAL ? s.replace(/ C[SD]T$/, " CT") : s;
  };
  F.daysAgo = function (v) { var d = parse(v); return d ? dayNo(new Date()) - dayNo(d) : NaN; };
  F.dayKey = function (v) { var d = parse(v); if (!d) return ""; var p = ymd(d); return p.year + "-" + p.month + "-" + p.day; };
  F.weekday = function (v) { var d = parse(v); return d ? WD.format(d) : ""; };
  F.date = function (v) {  // "Today" / "Yesterday" / "Nov 24" (+ year when not this year)
    var d = parse(v); if (!d) return ""; var ago = F.daysAgo(d);
    if (ago === 0) return "Today"; if (ago === 1) return "Yesterday";
    return clean((ymd(d).year === ymd(new Date()).year ? MD : MDY).format(d));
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
  // the start of a message as one line: hub/console/text.py `unmarked`, for what the browser draws itself
  F.plain = function (v) {
    var text = String(v == null ? "" : v), kept = [];
    var out = text.replace(/^[ \t]*```[\w+-]*[ \t]*$/gm, "").replace(/`([^`\n]+)`/g, function (m, c) { kept.push(c); return "\ue000" + (kept.length - 1) + "\ue001"; });
    out = out.replace(/!?\[([^\[\]\n]*)\]\((?:https?:\/\/|mailto:|\/|#)(?:[^()\s]|\([^()\s]*\))*\)/g, "$1")
      .replace(/!?\[([^\[\]\n]+)\]\((?:https?:\/\/|mailto:)[^()\s]*(?=…|$)/gm, "$1")
      .replace(/~~(?=\S)([^\n]+?\S)~~/g, "$1")
      .replace(/(^|[\s(\[{"'“‘—–:>-])\*\*(?=[^\s*\/.,)\]])([^\n]*?[^\s*\/(])\*\*(?![*\/])/gm, "$1$2")
      .replace(/^([ \t]*(?:(?:#{1,6}|[->*])[ \t]+)?)\*\*(?=[^\s*\/.,)\]"'a-z_])/gm, "$1");
    if (/(…|\.\.\.)\s*$/.test(text)) out = out.replace(/(^|\s)\*\*(?=[^\s*\/.,)\]"'a-z_])/g, "$1");
    out = out.replace(/`+|^[ \t]*#{1,6}[ \t]+/gm, "")
      .replace(/\ue000(\d+)\ue001/g, function (m, i) { return i < kept.length ? kept[i] : m; });
    return out.trim() ? out : text;
  };
  window.Fmt = F;
  doc.addEventListener("DOMContentLoaded", function () { F.fix(doc); });
  if (doc.readyState !== "loading") F.fix(doc);
  doc.addEventListener("htmx:afterSwap", function (e) { F.fix(e.target || doc); });
})();
