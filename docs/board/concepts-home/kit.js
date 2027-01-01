/* What the three concepts share: who needs what, the sheet with the answer, Undo, the theme. No library. Words are written as text. */
(function () {
  "use strict";
  var S = window.SAMPLE, doc = document, K = window.K = { frames: 0 }, sheet, toast, timer, back;
  K.still = matchMedia("(prefers-reduced-motion: reduce)"); K.phone = matchMedia("(max-width: 700px)");
  K.el = function (tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  K.project = function (id) { return S.projects.find(function (p) { return p.id === id; }); };
  K.need = function (pid) { return S.needs.find(function (n) { return n.project === pid; }); };
  K.css = function (name) { return getComputedStyle(doc.documentElement).getPropertyValue("--" + name).trim(); };
  K.ago = function (t) { var m = Math.abs(t), s = m < 60 ? m + " min" : Math.round(m / 60) + " h"; return t < 0 ? s + " ago" : "in " + s; };
  K.num = function (n) { return ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"][n] || String(n); };
  /* ---- the parts of Home that every concept has: talk, scratch pad, teams, news, what comes, plan ---- */
  function row(a, b, side, press) { var li = K.el("li"), x = K.el(press ? "button" : "div", "row"), w = K.el("span", "words"); if (press) { x.type = "button"; x.onclick = press; } w.append(K.el("strong", "", a), K.el("small", "", b)); x.append(w); if (side) x.append(side); li.append(x); return li; }
  function list(rows) { var u = K.el("ul", "rows seven"); rows.forEach(function (r) { u.append(r); }); if (rows.length > 7) { u.tabIndex = 0; u.setAttribute("role", "list"); } return u; }
  function part(cls, title, n) { var s = K.el("section", "part " + cls), h = K.el("h2", "", title); if (n > 1) h.append(" ", K.el("span", "n", n)); s.append(h); return s; }
  function line(place, button, done) { var f = K.el("form", "line"), t = K.el("textarea"), b = K.el("button", "", button); t.rows = 1; t.placeholder = place; t.setAttribute("aria-label", place); b.type = "submit"; f.append(t, b);
    t.onkeydown = function (e) { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); f.requestSubmit(); } }; f.onsubmit = function (e) { e.preventDefault(); var v = t.value.trim(); if (v) { t.value = ""; done(v); } }; return f; }
  K.talk = function () { var f = line("Ask Jarvis, or @ an agent", "Send", function () { say("Sent. In this sample nobody answers.", null); }); f.classList.add("talk"); return f; };
  K.pad = function () {
    var s = part("pad", "Scratch pad"), box = K.el("div"), word = { sent: "On it", ask: "Who gets this?", wait: "Goes out in 4 min" };
    function draw() { box.textContent = ""; box.append(list(S.notes.map(function (n) { return row(n.text, n.to || "Nobody yet", K.el("small", "state " + n.state, word[n.state])); }))); }
    s.append(line("An idea, a task, or several at once", "Add", function (v) { S.notes.unshift({ text: v, to: "", state: "wait" }); draw(); }), box); draw(); return s;
  };
  K.teams = function () { var s = part("teams", "Teams", S.teams.length), word = { w: "working", i: "resting", q: "waits for you" };
    s.append(list(S.teams.map(function (t) { var d = K.el("span", "dots"), c = {}; t.agents.forEach(function (a) { d.append(K.el("i", a)); c[a] = (c[a] || 0) + 1; }); d.setAttribute("role", "img"); d.setAttribute("aria-label", Object.keys(c).map(function (k) { return c[k] + " " + word[k]; }).join(", ")); d.title = d.getAttribute("aria-label"); return row(t.name, t.about, d); }))); return s; };
  K.news = function () { var s = part("news", "AI news", S.news.length); s.append(list(S.news.map(function (x) { return row(x.line, x.source); }))); return s; };
  K.coming = function () { var s = part("coming", "Coming up"); s.append(list(S.coming.map(function (c) { return row(c.text, K.project(c.project) ? K.project(c.project).name : "", null, function () { K.open(c.project); }); }))); return s; };
  K.plan = function () { var s = part("plan", "Claude plan"), P = S.plan; [["Today", P.day, "starts again at " + P.reset], ["This week", P.week, P.word]].forEach(function (x) { var m = K.el("meter"); m.max = 100; m.value = x[1]; m.setAttribute("aria-label", x[0]); s.append(K.el("p", "", x[0] + " " + x[1] + "% used"), m, K.el("small", "", x[2])); }); return s; };
  function tell(name, d) { doc.dispatchEvent(new CustomEvent(name, { detail: d })); }
  K.answer = function (n, choice) {
    var at = S.needs.indexOf(n), p = K.project(n.project), was = p.working; if (at < 0) return;
    S.needs.splice(at, 1); p.working = Math.max(1, was); K.close(); tell("changed", { project: p.id, answered: true });
    say(choice + ". " + n.who + " goes on.", function () { S.needs.splice(at, 0, n); p.working = was; tell("changed", { project: p.id }); });
  };
  function say(text, undo) {
    toast.textContent = ""; toast.append(K.el("span", "", text)); if (undo) { var b = K.el("button", "", "Undo"); b.type = "button"; toast.append(b);
    b.onclick = function () { toast.classList.remove("on"); undo(); }; } toast.classList.add("on"); clearTimeout(timer); timer = setTimeout(function () { toast.classList.remove("on"); }, 7000);
  }
  K.choices = function (n) {
    var box = K.el("div", "choices"); n.options.forEach(function (o) { var b = K.el("button"); b.type = "button"; b.append(K.el("strong", "", o.name), K.el("small", "", o.why)); b.onclick = function () { K.answer(n, o.name); }; box.append(b); }); return box;
  };
  K.points = function (n) { var u = K.el("ul", "points"); n.points.forEach(function (x) { u.append(K.el("li", "", x)); }); return u; };
  K.otherwise = function (n) { var p = K.el("p", "otherwise"); p.append(K.el("b", "", "If you do nothing: "), n.otherwise); return p; };
  K.open = function (pid) {
    var p = K.project(pid), n = K.need(pid), c = K.el("button", "close", "Close"); c.type = "button"; c.onclick = K.close; back = doc.activeElement; sheet.textContent = ""; sheet.append(c);
    if (n) sheet.append(K.el("span", "kind", n.kind + " · about " + n.min + " min" + (n.due ? " · due " + n.due : "")), K.el("h2", "", n.title), K.el("p", "muted", p.name + ", asked by " + n.who), K.points(n), K.choices(n), K.otherwise(n));
    else {
      sheet.append(K.el("h2", "", p.name), K.el("p", "muted", p.owner + " · " + p.done + " of " + p.total + " tasks done" + (p.due ? " · due " + p.due : ""))); var u = K.el("ul", "points");
      S.events.filter(function (e) { return e.project === pid; }).reverse().forEach(function (e) { u.append(K.el("li", "", e.text + " " + K.ago(e.t) + ".")); }); sheet.append(u);
    }
    sheet.classList.add("open"); sheet.setAttribute("aria-label", n ? n.title : p.name); c.focus({ preventScroll: true });
  };
  K.close = function () { if (!sheet.classList.contains("open")) return; sheet.classList.remove("open"); if (back && back.isConnected) back.focus({ preventScroll: true }); };
  /* draws only when it has a reason: `draw(now)` returns true while it wants another picture. Never more than `fps`, never while unseen. */
  K.loop = function (box, fps, draw) {
    var raf = 0, last = 0, seen = true;
    function tick(t) { raf = 0; if (doc.hidden || !seen) return; if (t - last < 1000 / fps - 2) { raf = requestAnimationFrame(tick); return; } last = t; K.frames++; if (draw(t) && !K.still.matches) raf = requestAnimationFrame(tick); }
    function wake() { if (!raf) raf = requestAnimationFrame(tick); }
    new IntersectionObserver(function (e) { seen = e[0].isIntersecting; if (seen) wake(); }).observe(box); doc.addEventListener("visibilitychange", wake); return wake;
  };
  var theme = new URLSearchParams(location.search).get("theme") || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
  doc.documentElement.dataset.theme = theme;
  doc.addEventListener("DOMContentLoaded", function () {
    sheet = K.el("aside", "sheet"); sheet.setAttribute("role", "dialog"); toast = K.el("div", "toast"); toast.setAttribute("role", "status"); doc.body.append(sheet, toast);
    doc.addEventListener("keydown", function (e) { if (e.key === "Escape") K.close(); });
    var amount = K.el("span", "amount"); amount.setAttribute("role", "group"); amount.setAttribute("aria-label", "How much sample data"); [1, 7, 40].forEach(function (n) { var x = K.el("a", "", n + (n === 1 ? " item" : " items")), u = new URLSearchParams(location.search); u.set("n", n); x.href = "?" + u; if (S.n === n) x.setAttribute("aria-current", "true"); amount.append(x); });
    var b = doc.getElementById("theme"); if (b) b.before(amount); if (b) b.onclick = function () { doc.documentElement.dataset.theme = doc.documentElement.dataset.theme === "dark" ? "light" : "dark"; tell("themed"); };
  });
})();
