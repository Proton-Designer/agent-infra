/* HOME-STREAM: the day from left to right. Each project flows; what waits for him stands still at "now". The words are buttons in
   the page; behind them a small shader on the graphics card draws the flow (OGL, fetched only on a wide screen). At most 30 pictures
   a second, none while unseen, one still picture with reduced motion; with no WebGL the buttons stand on their own. */
(function () {
  "use strict";
  var doc = document, box = doc.getElementById("st-box");
  if (!box) return;
  var over = doc.getElementById("st-over"), hours = doc.getElementById("st-hours"), say = doc.getElementById("st-say");
  var wide = matchMedia("(min-width: 761px)"), still = matchMedia("(prefers-reduced-motion: reduce)");
  var ROW = 68, GATE = 76, TOP = 10, W = 0, H = 0, lanes = [], past = 600, flow = null, was = "", seen = true, raf = 0, last = 0, t0 = 0;

  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function all(s, c) { return Array.prototype.slice.call(c.querySelectorAll(s)); }
  function read() {
    var data = doc.getElementById("st-data");
    if (!data) return false;
    var now = data.innerHTML + data.getAttribute("data-say");
    if (now === was) return false;  /* nothing new: the keyboard and the pointer stay where they are */
    was = now; past = 60 * Number(data.getAttribute("data-hours"));
    say.textContent = data.getAttribute("data-say");
    var y = TOP;
    lanes = all("[data-lane]", data).map(function (l) {
      var gates = all("[data-gate]", l), h = Math.max(ROW, gates.length * GATE + 8);
      var lane = { id: l.getAttribute("data-lane"), name: l.getAttribute("data-name"), status: l.getAttribute("data-status"), working: Number(l.getAttribute("data-working")), start: Number(l.getAttribute("data-start")), events: all("i", l).map(function (e) { return { t: Number(e.getAttribute("data-t")), text: e.getAttribute("data-text") }; }), hold: l.hasAttribute("data-hold"), gates: gates, top: y, y: y + 42, h: h };
      y += h;
      return lane;
    });
    over.style.height = y + TOP + "px";
    return true;
  }
  function nowX() { return Math.round(W * 0.6); }
  function x(t) { return nowX() + Math.max(t, -past) / past * (nowX() - 28); }
  function ago(t) { var m = Math.abs(t); return (m < 60 ? m + " min" : Math.round(m / 60) + " h") + " ago"; }
  function put(e, a, b) { e.style.left = a.toFixed(1) + "px"; e.style.top = b.toFixed(1) + "px"; over.appendChild(e); return e; }

  function draw() {
    var held = doc.activeElement && box.contains(doc.activeElement) ? doc.activeElement.id : "";
    over.textContent = ""; hours.textContent = "";
    for (var h = past - 120; h > 0; h -= 120) { var s = el("span", "", h / 60 + " h ago"); s.style.left = x(-h) - 22 + "px"; hours.appendChild(s); }
    var b = el("b", "", "Now"); b.style.left = nowX() - 14 + "px"; hours.appendChild(b);
    put(el("div", "st-now"), nowX(), 0);
    lanes.forEach(function (l, n) {
      var name = el(l.id ? "button" : "span", "st-name");
      name.appendChild(el("span", "st-nm", l.name));
      name.appendChild(el("small", "", l.status));
      if (l.id) { name.type = "button"; name.id = "st-n-" + n; name.setAttribute("data-drawer", "/dashboard/home-next/project/" + encodeURIComponent(l.id)); }
      put(name, 0, l.y - 38);
      /* nothing happened: its name stands at the start */
      var near = nowX() - name.offsetWidth - 14;
      name.style.left = (l.start < 0 ? Math.max(28, Math.min(x(l.start) - 4, near)) : l.events.length ? 28 : Math.max(28, near)) + "px";
      l.events.forEach(function (e, k) {
        var d = el("button", "st-ev"), tip = el("span", "", e.text);
        d.type = "button"; d.id = "st-e-" + n + "-" + k; d.setAttribute("aria-label", e.text + ", " + ago(e.t));
        tip.appendChild(el("small", "", ago(e.t))); d.appendChild(tip); put(d, x(e.t), l.y);
      });
      l.gates.forEach(function (g, k) {
        var href = g.getAttribute("data-href"), go = el(href ? "a" : "button", "st-gate");
        go.id = "st-g-" + g.getAttribute("data-gate");
        if (href) go.href = href; else { go.type = "button"; go.setAttribute("data-drawer", g.getAttribute("data-open")); }
        go.appendChild(el("strong", "", g.getAttribute("data-title"))); go.appendChild(el("small", "", g.getAttribute("data-small")));
        go.title = g.getAttribute("data-title");
        put(go, nowX() + 18, l.y - 26 + k * GATE);
      });
    });
    if (held) { var back = doc.getElementById(held); if (back) back.focus({ preventScroll: true }); }
  }

  /* one strip per project; per frame only the clock changes */
  var VERT = "attribute vec2 position; attribute float side; varying float vSide; varying float vX; uniform vec2 uSize; uniform float uScroll; void main(){ vSide=side; vX=position.x; gl_Position=vec4(position.x/uSize.x*2.-1., 1.-(position.y-uScroll)/uSize.y*2., 0., 1.); }";
  var FRAG = "precision highp float; varying float vSide; varying float vX; uniform vec3 uColor; uniform vec3 uHold; uniform float uTime, uNow, uStart, uOpen, uWork, uSeed;" +
    "float n(float p){ return sin(p)*.5+sin(p*.47+1.7)*.3+sin(p*1.9+uSeed)*.2; }" +
    "void main(){ float past=step(vX,uNow); float d=abs(vSide); float wob=n(vX*.012-uTime*(.5+uWork*.35)+uSeed)*.16; float body=smoothstep(1.,.25,abs(vSide+wob*.5)+.1);" +
    "float lines=.5+.5*sin(vSide*9.+n(vX*.02-uTime*(.9+uWork*.5)+uSeed*3.)*3.2); float flow=.5+.5*n(vX*.03-uTime*(1.2+uWork)+lines*1.4+uSeed*5.);" +
    "float a=body*(.24+.3*lines+.34*flow); vec3 col=uColor;" +
    "float pool=(1.-uOpen)*smoothstep(uNow-190.,uNow-6.,vX)*past; col=mix(col,uHold,pool); a=mix(a,body*.95,pool*.8);" +
    "float later=uOpen*smoothstep(.34,.1,d)*.5*smoothstep(uNow+420.,uNow+30.,vX);" +
    "a=mix(a,later,smoothstep(uNow-25.,uNow+25.,vX)); a*=smoothstep(uStart,uStart+90.,vX); gl_FragColor=vec4(col*a,a); }";

  function colour(name) {
    var c = doc.createElement("canvas").getContext("2d");
    c.fillStyle = getComputedStyle(box).getPropertyValue(name).trim() || "#888888";
    var h = c.fillStyle;
    return [1, 3, 5].map(function (i) { return parseInt(h.substr(i, 2), 16) / 255; });
  }
  /* one graphics context for the whole session: the screen is left and opened again without a page load, and a browser allows only
     a few contexts. The library stays loaded too, so a later visit builds from it at once. */
  function context(O) {
    var k = window.stGl;
    if (k && !k.r.gl.isContextLost()) return k;
    var r;
    try { r = new O.Renderer({ alpha: true, premultipliedAlpha: true, antialias: false, dpr: Math.min(1.5, window.devicePixelRatio || 1), powerPreference: "low-power" }); } catch (e) { r = null; }
    if (!r || !r.gl) return null;
    var U = { uSize: { value: [1, 1] }, uScroll: { value: 0 }, uColor: { value: [0, 0, 0] }, uHold: { value: [0, 0, 0] }, uTime: { value: 0 }, uNow: { value: 0 }, uStart: { value: 0 }, uOpen: { value: 1 }, uWork: { value: 0 }, uSeed: { value: 0 } };
    var prog = new O.Program(r.gl, { vertex: VERT, fragment: FRAG, transparent: true, depthTest: false, cullFace: false, uniforms: U });
    prog.setBlendFunc(r.gl.ONE, r.gl.ONE_MINUS_SRC_ALPHA);
    window.stGl = { r: r, U: U, prog: prog, shapes: [] };
    return window.stGl;
  }
  function build(O) {
    var kept = !flow && O && context(O);
    if (!kept) return;
    var r = kept.r, U = kept.U, prog = kept.prog, gl = r.gl, scene = new O.Transform(), strips = [], N = 90;
    gl.canvas.setAttribute("aria-hidden", "true"); box.insertBefore(gl.canvas, over); box.classList.add("gl"); gl.clearColor(0, 0, 0, 0);
    function shape() {
      strips.forEach(function (s) { s.m.setParent(null); });
      kept.shapes.splice(0).forEach(function (g) { g.remove(); });  /* their buffers, also an earlier visit's */
      var busy = colour("--accent"), quiet = colour("--muted");
      r.setSize(W, H); U.uHold.value = colour("--warn"); U.uSize.value = [W, H]; U.uNow.value = nowX();
      strips = lanes.map(function (l, i) {
        var a = new Float32Array((N + 1) * 4), side = new Float32Array((N + 1) * 2), start = Math.max(0, x(l.start) - 20);
        for (var k = 0; k <= N; k++) {
          var X = start + (W - start) * k / N, w = 0.34;
          l.events.forEach(function (e) { var d = (X - x(e.t)) / 70; if (d > -1.4) w += 0.3 * Math.exp(-Math.max(0, d) * 0.35) * Math.min(1, (d + 1.4) / 1.4); });
          w = Math.min(1, w) * 20;
          /* past "now" it narrows over a short way: a step there shows as a notch */
          var after = Math.max(0, Math.min(1, (X - nowX() + 30) / 90)); w += (Math.max(w * 0.6, 12) - w) * after * after * (3 - 2 * after);
          a[k * 4] = a[k * 4 + 2] = X; a[k * 4 + 1] = l.y - w; a[k * 4 + 3] = l.y + w; side[k * 2] = -1; side[k * 2 + 1] = 1;
        }
        var g = new O.Geometry(gl, { position: { size: 2, data: a }, side: { size: 1, data: side } });
        kept.shapes.push(g);
        var s = { l: l, start: start, seed: i * 1.7, color: l.hold ? colour("--warn") : l.working || l.gates.length ? busy : quiet };
        s.m = new O.Mesh(gl, { mode: gl.TRIANGLE_STRIP, geometry: g, program: prog });
        s.m.frustumCulled = false; s.m.setParent(scene);
        s.m.onBeforeRender(function () { U.uColor.value = s.color; U.uStart.value = s.start; U.uOpen.value = s.l.gates.length ? 0 : 1; U.uWork.value = s.l.working; U.uSeed.value = s.seed; });
        return s;
      });
    }
    function frame(t) {
      var top = box.scrollTop;
      if (!t0) t0 = t;
      U.uScroll.value = top; U.uTime.value = still.matches ? 4 : (t - t0) / 1000;
      strips.forEach(function (s) { s.m.visible = s.l.top + s.l.h > top - 40 && s.l.top < top + H + 40; });
      r.render({ scene: scene, sort: false, frustumCull: false });
    }
    flow = { shape: shape, frame: frame };
    shape(); wake();
  }
  function tick(t) {
    raf = 0;
    if (!flow || !box.isConnected || doc.hidden || !seen || !wide.matches) return;  /* left: the loop ends */
    if (t - last < 1000 / 30 - 2) { raf = requestAnimationFrame(tick); return; }
    last = t; flow.frame(t);
    if (!still.matches) raf = requestAnimationFrame(tick);
  }
  function wake() { if (flow && !raf) raf = requestAnimationFrame(tick); }

  function canDraw() {  /* asked first: the library writes an error of its own where there is no graphics context */
    var c = doc.createElement("canvas");
    return !!(c.getContext("webgl2") || c.getContext("webgl"));
  }
  function size() {
    if (!wide.matches) return;
    W = box.clientWidth; H = box.clientHeight;
    if (!W) return;
    read(); draw();
    if (flow) { flow.shape(); wake(); }
    else if (window.O) build(window.O);  /* back on Home: the library is here already */
    else if (canDraw()) {
      var tag = doc.getElementById("st-ogl"), made = !tag;
      if (made) { tag = el("script"); tag.id = "st-ogl"; tag.src = box.getAttribute("data-ogl"); }
      tag.onload = function () { build(window.O); };  /* also one that an earlier visit left still loading */
      if (made) doc.head.appendChild(tag);
    }
  }
  /* the quiet line: what is folded away opens in place, and stays open over the 30 s redraw */
  var open = {};
  function folds() {
    var page = box.closest(".hx");
    Object.keys(open).forEach(function (k) {
      page.classList.toggle("st-open-" + k, open[k]);
      var b = doc.querySelector('[data-st-open="' + k + '"]');
      if (b) b.setAttribute("aria-expanded", open[k] ? "true" : "false");
    });
  }
  doc.addEventListener("click", function (e) {
    var t = e.target.closest && e.target.closest("[data-st-open]");
    if (!t) return;
    var k = t.getAttribute("data-st-open"); open[k] = !open[k]; folds();
  });
  doc.addEventListener("htmx:afterSettle", folds);
  new ResizeObserver(size).observe(box);
  new IntersectionObserver(function (e) { seen = e[0].isIntersecting; wake(); }).observe(box);
  doc.addEventListener("visibilitychange", wake);
  box.addEventListener("scroll", wake, { passive: true });
  doc.addEventListener("htmx:afterSettle", function () {
    if (!wide.matches || !read()) return;
    H = box.clientHeight; draw();
    if (flow) { flow.shape(); wake(); }
  });
})();
