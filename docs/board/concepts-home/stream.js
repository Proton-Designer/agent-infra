(function () {
  "use strict";
  var S = window.SAMPLE, K = window.K, el = K.el, doc = document, box = doc.getElementById("stream"), over = doc.getElementById("over"), lanes = doc.getElementById("lanes");
  var PAST = 660, SOON = 480, ROW = 68, TOP = 14, NS = "http://www.w3.org/2000/svg", W = 0, H = 0, stream = null;
  var order = S.projects.slice().sort(function (a, b) { return place(a) - place(b) || last(b) - last(a); }); // what waits for you comes first, in the order of Needs you, then what moved last
  function place(p) { var i = S.needs.findIndex(function (n) { return n.project === p.id; }); return i < 0 ? 1000 : i; }
  function words(n) { return n ? K.num(n) + (n === 1 ? " thing stands" : " things stand") + " still until you answer." : "Everything flows."; }
  function last(p) { var t = -PAST; S.events.forEach(function (x) { if (x.project === p.id) t = x.t; }); return t; }
  function asks(p) { return S.needs.filter(function (n) { return n.project === p.id; }).length; }
  doc.getElementById("talk").append(K.talk()); doc.getElementById("shelf").append(K.pad(), K.teams(), K.news(), K.plan());
  doc.getElementById("date").textContent = S.date;
  function first(p) { var e = S.events.find(function (x) { return x.project === p.id; }); return e ? e.t : 0; }
  function nowX() { return W * 0.6; }
  function x(t) { return t < 0 ? nowX() + t / PAST * (nowX() - 28) : nowX() + t / SOON * (W - nowX() - 20); }
  function y(i) { return TOP + i * ROW + 42; }
  function put(e, a, b) { e.style.transform = "translate(" + a.toFixed(1) + "px," + b.toFixed(1) + "px)"; over.append(e); return e; }
  function words_() {
    doc.getElementById("say").textContent = words(S.needs.length); over.textContent = ""; over.style.height = TOP * 2 + order.length * ROW + "px"; var hours = doc.getElementById("hours"); hours.textContent = ""; if (K.phone.matches) return light();
    [-600, -480, -360, -240, -120].forEach(function (t) { var h = el("span", "", K.ago(t)); h.style.left = x(t) - 20 + "px"; hours.append(h); }); var b0 = el("b", "", "Now"); b0.style.left = nowX() - 14 + "px"; hours.append(b0); put(el("div", "now"), nowX(), 0); arcs();
    order.forEach(function (p, i) {
      var b = el("button", "name", p.name), n = K.need(p.id); b.type = "button"; b.append(el("small", "", p.done === p.total ? "Done" : p.working ? p.working + " at work" : n ? "waits for you" : "resting")); b.onclick = function () { K.open(p.id); }; put(b, 0, 0); put(b, Math.max(28, Math.min(x(first(p)) - 4, nowX() - b.offsetWidth - 14)), y(i) - 38);
      S.events.forEach(function (e) { if (e.project !== p.id) return; var d = put(el("button", "ev"), x(e.t), y(i)), s = el("span", "", e.text); d.type = "button"; d.setAttribute("aria-label", e.text + " " + K.ago(e.t)); d.onclick = function () { K.open(p.id); }; s.append(el("br"), K.ago(e.t)); d.append(s); });
      if (n) { var g = el("button", "gate"); g.type = "button"; g.append(el("strong", "", n.title), el("small", "", "about " + n.min + " min" + (n.due ? " · due " + n.due : "") + (asks(p) > 1 ? " · and " + (asks(p) - 1) + " more" : ""))); g.onclick = function () { K.open(p.id); }; put(g, nowX(), y(i)); }
      else S.coming.forEach(function (c) { if (c.project === p.id) put(el("span", "soon", c.text), Math.min(x(c.t), W - 230), y(i) - 22); });
    });
  }
  function arcs() { // something was handed from one project to another
    var g = doc.createElementNS(NS, "svg"); g.setAttribute("width", W); g.setAttribute("height", TOP * 2 + order.length * ROW); g.setAttribute("aria-hidden", "true"); over.append(g);
    S.links.forEach(function (l) { var a = order.findIndex(function (p) { return p.id === l.from; }), b = order.findIndex(function (p) { return p.id === l.to; }); if (a < 0 || b < 0) return; var X = x(l.t), p = doc.createElementNS(NS, "path"); p.setAttribute("d", "M" + X + " " + y(a) + "C" + (X + 46) + " " + y(a) + " " + (X - 10) + " " + y(b) + " " + (X + 36) + " " + y(b)); g.append(p); });
  }
  function light() {
    lanes.textContent = "";
    function group(title, cls, rows) { if (!rows.length) return; var o = el("ol", cls); rows.forEach(function (r) { var li = el("li"), b = el("button"); b.type = "button"; b.append(el("strong", "", r[0]), el("small", "", r[1])); b.onclick = function () { K.open(r[2], r[3]); }; li.append(b); o.append(li); }); lanes.append(el("h2", "", title), o); }
    group("Now, waiting for you", "wait", S.needs.map(function (n) { return [n.title, K.project(n.project).name + " · " + n.min + " min", n.project, n]; }));
    group("Coming up", "soon2", S.coming.map(function (c) { return [c.text, K.project(c.project).name, c.project]; }));
    group("While you were away", "", S.events.slice().reverse().map(function (e) { return [e.text, K.project(e.project).name + " · " + K.ago(e.t), e.project]; }));
  }

  /* one strip per project. The picture of the flow is a small program on the graphics card; per frame only the clock changes */
  var VERT = "attribute vec2 position; attribute float side; varying float vSide; varying float vX; uniform vec2 uSize; uniform float uScroll; void main(){ vSide=side; vX=position.x; gl_Position=vec4(position.x/uSize.x*2.-1., 1.-(position.y-uScroll)/uSize.y*2., 0., 1.); }";
  var FRAG = "precision highp float; varying float vSide; varying float vX; uniform vec3 uColor; uniform vec3 uHold; uniform float uTime, uNow, uStart, uOpen, uWork, uGain, uSeed;" +
    "float n(float p){ return sin(p)*.5+sin(p*.47+1.7)*.3+sin(p*1.9+uSeed)*.2; }" +
    "void main(){ float past=step(vX,uNow); float d=abs(vSide); float wob=n(vX*.012-uTime*(.5+uWork*.35)+uSeed)*.16; float body=smoothstep(1.,.25,abs(vSide+wob*.5)+.1);" +
    "float lines=.5+.5*sin(vSide*9.+n(vX*.02-uTime*(.9+uWork*.5)+uSeed*3.)*3.2); float flow=.5+.5*n(vX*.03-uTime*(1.2+uWork)+lines*1.4+uSeed*5.);" +
    "float a=body*(.24+.3*lines+.34*flow); vec3 col=uColor;" +
    "float pool=(1.-uOpen)*smoothstep(uNow-190.,uNow-6.,vX)*past; col=mix(col,uHold,pool); a=mix(a,body*.95,pool*.8);" +
    "float dash=step(.45,fract(vX/14.)); float later=(1.-past)*uOpen*smoothstep(.34,.1,d)*mix(.55,dash*.5,1.-step(.5,uWork))*smoothstep(uNow+420.,uNow+30.,vX);" +
    "a=mix(later,a,past); a*=smoothstep(uStart,uStart+90.,vX)*uGain; gl_FragColor=vec4(col*a,a); }";
  function rgb(s) { var c = el("canvas").getContext("2d"); c.fillStyle = s; var h = c.fillStyle; return [1, 3, 5].map(function (i) { return parseInt(h.substr(i, 2), 16) / 255; }); }
  function build(O) {
    var r; try { r = new O.Renderer({ alpha: true, premultipliedAlpha: true, antialias: false, dpr: Math.min(1.5, devicePixelRatio || 1), powerPreference: "low-power" }); } catch (e) { box.classList.add("plain"); return; }
    var gl = r.gl, scene = new O.Transform(), strips = [], N = 90, t0 = 0; if (!gl) return; gl.canvas.setAttribute("aria-hidden", "true"); box.insertBefore(gl.canvas, over); gl.clearColor(0, 0, 0, 0);
    var U = { uSize: { value: [1, 1] }, uScroll: { value: 0 }, uColor: { value: [0, 0, 0] }, uHold: { value: [0, 0, 0] }, uTime: { value: 0 }, uNow: { value: 0 }, uStart: { value: 0 }, uOpen: { value: 1 }, uWork: { value: 0 }, uGain: { value: 1 }, uSeed: { value: 0 } };
    var prog = new O.Program(gl, { vertex: VERT, fragment: FRAG, transparent: true, depthTest: false, cullFace: false, uniforms: U }); prog.setBlendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    order.forEach(function (p, i) {
      var g = new O.Geometry(gl, { position: { size: 2, data: new Float32Array((N + 1) * 4), usage: gl.DYNAMIC_DRAW }, side: { size: 1, data: new Float32Array((N + 1) * 2).map(function (_, k) { return k % 2 ? 1 : -1; }) } });
      var s = { p: p, g: g, seed: i * 1.7, start: 0, color: [0, 0, 0], open: K.need(p.id) ? 0 : 1 }, m = s.m = new O.Mesh(gl, { mode: gl.TRIANGLE_STRIP, geometry: g, program: prog }); m.frustumCulled = false; m.setParent(scene);
      m.onBeforeRender(function () { U.uColor.value = s.color; U.uStart.value = s.start; U.uOpen.value = s.open; U.uWork.value = s.p.working; U.uSeed.value = s.seed; }); strips.push(s);
    });
    function shape() {
      r.setSize(W, H); strips.forEach(function (s, i) {
        var a = s.g.attributes.position.data, start = Math.max(0, x(first(s.p)) - 20), ev = S.events.filter(function (e) { return e.project === s.p.id; }), thick = 20;
        for (var k = 0; k <= N; k++) { var X = start + (W - start) * k / N, w = 0.34; ev.forEach(function (e) { var d = (X - x(e.t)) / 70; if (d > -1.4) w += 0.3 * Math.exp(-Math.max(0, d) * 0.35) * Math.min(1, (d + 1.4) / 1.4); }); w = Math.min(1, w) * thick; if (X > nowX()) w = Math.max(w * 0.6, 12); a[k * 4] = a[k * 4 + 2] = X; a[k * 4 + 1] = y(i) - w; a[k * 4 + 3] = y(i) + w; }
        s.g.attributes.position.needsUpdate = true; s.start = start; U.uSize.value = [W, H]; U.uNow.value = nowX();
      });
    }
    function paint() { var a = rgb(K.css("accent")), ok = rgb(K.css("ok")), w = rgb("#f5a524"), m = rgb(K.css("muted")); strips.forEach(function (s) { var p = s.p; s.color = p.done === p.total ? ok : p.working || K.need(p.id) ? a : m; }); U.uHold.value = w; U.uGain.value = doc.documentElement.dataset.theme === "light" ? 1.15 : 1; }
    var wake = K.loop(box, 30, function (t) { if (!t0) t0 = t; var top = U.uScroll.value = box.scrollTop; U.uTime.value = K.still.matches ? 4 : (t - t0) / 1000; strips.forEach(function (s, i) { s.m.visible = y(i) > top - 40 && y(i) < top + H + 40; var to = K.need(s.p.id) ? 0 : 1; s.open = K.still.matches ? to : s.open + (to - s.open) * 0.08; }); r.render({ scene: scene, sort: false, frustumCull: false }); return true; }); box.addEventListener("scroll", wake, { passive: true });
    stream = { wake: wake, size: function () { shape(); wake(); }, changed: function () { paint(); wake(); } }; paint(); stream.size(); doc.addEventListener("themed", stream.changed);
  }
  function size() { over.style.height = TOP * 2 + order.length * ROW + "px"; W = box.clientWidth; H = box.clientHeight; words_(); if (stream && W) stream.size(); }
  new ResizeObserver(size).observe(box); size();
  doc.addEventListener("changed", function () { words_(); if (stream) stream.changed(); });
  if (!K.phone.matches) { var s = el("script"); s.src = "vendor/ogl-1.0.11.parts.min.js"; s.onload = function () { build(window.O); }; doc.head.append(s); }
})();
