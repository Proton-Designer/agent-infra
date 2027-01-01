(function () {
  "use strict";
  var S = window.SAMPLE, K = window.K, el = K.el, lead = document.getElementById("lead"), next = document.getElementById("next"), news = document.getElementById("news");
  document.getElementById("date").textContent = S.date;
  function draw() {
    var n = S.needs[0], hello = el("p", "hello"), total = S.needs.reduce(function (a, x) { return a + x.min; }, 0);
    hello.append(el("b", "", S.hello + ". "), (n ? K.num(S.needs.length) + (S.needs.length === 1 ? " thing needs" : " things need") : "Nothing needs") + " you" + (n ? ", about " + total + " minutes in all." : ".")); lead.textContent = ""; lead.append(hello); next.textContent = "";
    if (!n) { lead.append(el("h1", "", "All clear. Everyone is working."), el("p", "by", S.projects.filter(function (p) { return p.working; }).length + " projects are moving without you.")); }
    else {
      var h = el("h1", "", n.title), story = el("div", "story"), left = el("div", "left"), later = el("button", "later", "Later"); h.style.viewTransitionName = "q-" + n.id; later.type = "button";
      later.onclick = function () { change(function () { S.needs.push(S.needs.shift()); }); };
      left.append(K.points(n), K.otherwise(n)); if (S.needs.length > 1) left.append(later); story.append(left, K.choices(n));
      lead.append(el("span", "kind", n.kind + " · about " + n.min + " min" + (n.due ? " · due " + n.due : "")), h, el("p", "by", K.project(n.project).name + ", asked by " + n.who), story);
    }
    S.needs.slice(1).forEach(function (x) {
      var li = el("li"), b = el("button"), t = el("strong", "", x.title); b.type = "button"; t.style.viewTransitionName = "q-" + x.id; b.append(t, el("small", "", K.project(x.project).name + " · " + x.min + " min"));
      b.onclick = function () { change(function () { S.needs.splice(S.needs.indexOf(x), 1); S.needs.unshift(x); }); scrollTo({ top: 0, behavior: K.still.matches ? "auto" : "smooth" }); }; li.append(b); next.append(li);
    });
    if (S.needs.length < 2) next.append(el("li", "none", "Nothing more."));
  }
  function change(f) { if (document.startViewTransition && !K.still.matches) document.startViewTransition(function () { f(); draw(); }); else { f(); draw(); } }
  document.addEventListener("changed", function () { change(function () {}); });
  document.getElementById("write").append(K.pad()); document.getElementById("write").prepend(el("div", "left2")); document.querySelector(".left2").append(K.talk(), K.teams()); document.getElementById("desk").append(K.coming(), K.news(), K.plan());
  var all = document.getElementById("all");
  S.projects.map(function (p) { return { p: p, e: S.events.filter(function (e) { return e.project === p.id; }).reverse() }; }).filter(function (x) { return x.e.length; }).sort(function (a, b) { return b.e[0].t - a.e[0].t; }).forEach(function (x, k) {
    var a = el("article"); if (k > (K.phone.matches ? 3 : 8)) a.hidden = true; var h = el("h3"), b = el("button", "", x.p.name), bar = el("div", "bar"); b.type = "button"; b.onclick = function () { K.open(x.p.id); }; h.append(b); a.append(h);
    x.e.forEach(function (e) { a.append(el("p", "", e.text)); }); for (var i = 0; i < x.p.total; i++) bar.append(el("i", i < x.p.done ? "on" : "")); bar.setAttribute("aria-hidden", "true");
    a.append(bar, el("small", "", x.p.done + " of " + x.p.total + " done · " + x.p.owner)); news.append(a);
  });
  all.textContent = "All " + news.children.length + " projects"; all.hidden = !news.querySelector("[hidden]"); all.onclick = function () { news.querySelectorAll("[hidden]").forEach(function (a) { a.hidden = false; }); all.hidden = true; };
  draw();
})();
