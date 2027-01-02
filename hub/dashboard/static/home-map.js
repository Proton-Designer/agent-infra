/* The live map of the hub on Home (item 12). Teams circle the hub, their agents circle them, agents of their own are farther out;
   light runs along a line when messages really went that way in the last minutes. Drawn on a plain canvas: no library, no work for the
   Mini, at most 30 pictures a second and none while nobody looks. "Less motion" gets one still picture. Names are written as text. */
(function () {
  "use strict";
  var doc = document, box = doc.getElementById("h-map");
  if (!box || !doc.createElement("canvas").getContext) return;
  /* HOME-STREAM: on a wide screen the stream is Home's picture and this map is on Agents */
  if (doc.querySelector(".hx.stream") && window.matchMedia("(min-width: 761px)").matches) return;
  /* HOME-PHONE: no 3D on the phone's four screens */
  if (doc.querySelector(".hx.phone") && window.matchMedia("(max-width: 760px)").matches) return;
  var canvas = doc.createElement("canvas"), g = canvas.getContext("2d"), tip = doc.createElement("div"), btn = doc.createElement("button");
  var list = doc.createElement("nav"), say = doc.getElementById("h-mapsay");
  var OFF = "os-map-off", still = window.matchMedia("(prefers-reduced-motion: reduce)");
  var W = 0, H = 0, R = 1, D = null, nodes = [], at = {}, sparks = [], C = {}, phone = false;
  var turn = 0.4, tilt = -0.38, speed = 0.05, drag = null, over = null, picked = null, drift = 0, last = 0, seen = true, raf = 0, timer = 0, gone = false, shape = "";

  canvas.setAttribute("aria-hidden", "true"); tip.className = "h-maptip"; tip.hidden = true;
  tip.addEventListener("click", function () { if (picked) location.assign(picked.href); });
  btn.type = "button"; btn.className = "h-mapbtn"; btn.id = "h-mapbtn"; list.className = "h-maplist"; list.setAttribute("aria-label", "Teams and agents");
  box.insertBefore(canvas, box.firstChild); box.appendChild(tip); box.appendChild(list); box.appendChild(btn);

  function off() { try { return localStorage.getItem(OFF) === "1"; } catch (e) { return false; } }
  function show() {
    var o = off(); box.classList.toggle("off", o); btn.textContent = o ? "Show the map" : "Hide the map";
    if (o) { cancelAnimationFrame(raf); raf = 0; } else { size(); load(); wake(); }
  }
  btn.addEventListener("click", function () { try { if (off()) localStorage.removeItem(OFF); else localStorage.setItem(OFF, "1"); } catch (e) {} show(); });

  function colours() {
    var s = getComputedStyle(doc.documentElement);
    ["accent", "ok", "info", "muted", "warn", "fg"].forEach(function (k) { C[k] = s.getPropertyValue("--" + k).trim(); });
    // a glow fades into the same colour without any of it: "transparent" is black without any, which greys a light page
    C.none = {}; ["accent", "ok", "info", "muted", "warn", "fg"].forEach(function (k) { g.fillStyle = "#000"; g.fillStyle = C[k]; var h = g.fillStyle; C.none[C[k]] = h.charAt(0) === "#" ? h + "00" : h.replace(/[\d.]+\)$/, "0)"); });
  }
  function size() {
    var r = box.getBoundingClientRect(), d = Math.min(2, window.devicePixelRatio || 1);
    W = r.width; H = r.height; phone = W < 700; canvas.width = Math.round(W * d); canvas.height = Math.round(H * d);
    g.setTransform(d, 0, 0, d, 0, 0); R = phone ? Math.min(W * 0.31, 130) : Math.min(H * 0.62, W * 0.25); colours();
  }

  /* the hub itself: points spread evenly over a ball */
  var ball = [];
  (function () { var n = 260, a = Math.PI * (3 - Math.sqrt(5)); for (var i = 0; i < n; i++) { var y = 1 - 2 * (i + 0.5) / n, r = Math.sqrt(1 - y * y); ball.push([Math.cos(a * i) * r, y, Math.sin(a * i) * r]); } })();
  var dust = []; for (var i = 0; i < 70; i++) dust.push([Math.random() * 3.4 - 1.7, Math.random() * 1.8 - 0.9, Math.random() * 3.4 - 1.7]);

  /* x, y, z around the hub -> a place on the canvas; k: how near it is */
  function place(p) {
    var ca = Math.cos(turn), sa = Math.sin(turn), x = p[0] * ca - p[2] * sa, z = p[0] * sa + p[2] * ca;
    var lean = phone ? tilt * 0.6 : tilt, ct = Math.cos(lean), st = Math.sin(lean), y = p[1] * ct - z * st; z = p[1] * st + z * ct;
    var k = 2.9 / (2.9 + z);
    return { x: (phone ? W / 2 : W * 0.69) + x * R * k, y: (phone ? H * 0.58 : H * 0.53) + y * R * k, k: k, z: z };
  }

  function build(d) {
    D = d; nodes = []; at = { hub: { key: "hub", p: [0, 0, 0] } };
    var n = d.teams.length;
    d.teams.forEach(function (t, i) {
      var a = 2 * Math.PI * i / Math.max(n, 1), o = { key: "team:" + t.id, kind: "team", name: t.name, href: t.href, base: a, r: 0.86, h: Math.sin(a * 2 + 1) * 0.16, on: t.status === "running", size: 7, members: t.members,
        note: t.status !== "running" ? t.status : t.members.filter(function (m) { return m.state === "busy"; }).length + " of " + t.members.length + " at work" };
      nodes.push(o); at[o.key] = o;
    });
    d.agents.forEach(function (x, i) {
      var a = 2 * Math.PI * i / Math.max(d.agents.length, 1) + 0.35, o = { key: "agent:" + x.id, kind: "agent", name: x.name, href: x.href, base: a, r: 1.32, h: Math.cos(a * 3) * 0.24, on: true, busy: x.state === "busy", size: 4, note: x.state === "busy" ? "at work" : "online" };
      nodes.push(o); at[o.key] = o;
    });
    if (picked) { picked = at[picked.key] || null; over = picked; }
    if (say) say.textContent = d.online + " agents online, " + d.busy + " at work" + (d.messages ? ", " + d.messages + (d.messages === 1 ? " message" : " messages") + " in the last 10 minutes" : "");
    var now = JSON.stringify(nodes.map(function (o) { return [o.key, o.name]; }));
    if (now !== shape && !list.contains(doc.activeElement)) {
      shape = now; list.replaceChildren();
      nodes.forEach(function (o) { var a = doc.createElement("a"); a.href = o.href; a.textContent = o.name; list.appendChild(a); list.appendChild(doc.createTextNode(" ")); });
    }
  }
  function where(o, t) { if (o.key === "hub") return [0, 0, 0]; var a = o.base + t * (o.kind === "team" ? 0.035 : -0.022); return [Math.cos(a) * o.r, o.h, Math.sin(a) * o.r]; }

  function dot(p, size, colour, alpha, glow) {
    if (glow) {
      var s = size * glow, f = g.createRadialGradient(p.x, p.y, 0, p.x, p.y, s); f.addColorStop(0, colour); f.addColorStop(1, C.none[colour] || "transparent");
      g.globalAlpha = alpha * 0.34; g.fillStyle = f; g.beginPath(); g.arc(p.x, p.y, s, 0, 7); g.fill();
    }
    g.globalAlpha = alpha; g.fillStyle = colour; g.beginPath(); g.arc(p.x, p.y, size, 0, 7); g.fill();
  }
  function ring(r, alpha) {
    g.strokeStyle = C.accent; g.lineWidth = 1; g.globalAlpha = alpha; g.beginPath();
    for (var i = 0; i <= 72; i++) { var q = place([Math.cos(i / 72 * 6.2832) * r, 0, Math.sin(i / 72 * 6.2832) * r]); if (i) g.lineTo(q.x, q.y); else g.moveTo(q.x, q.y); }
    g.stroke();
  }
  /* the way between two: over the hub, not through it */
  function mid(a, b) { var m = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2 - 0.38, (a[2] + b[2]) / 2]; return m; }
  function along(a, m, b, u) { var v = 1 - u; return [0, 1, 2].map(function (i) { return v * v * a[i] + 2 * v * u * m[i] + u * u * b[i]; }); }

  function draw(t) {
    g.clearRect(0, 0, W, H);
    dust.forEach(function (d) { var p = place(d); dot(p, 0.8 * p.k, C.fg, 0.16 * p.k); });
    ring(0.86, 0.16); ring(1.32, 0.08);
    var breath = 1 + Math.sin(t * 0.9) * 0.02;
    nodes.forEach(function (o) { o.w = where(o, drift); o.s = place(o.w); });
    var hub = place([0, 0, 0]); dot(hub, 10, C.accent, 0.9, 9);
    var back = nodes.filter(function (o) { return o.s.z > 0; }), front = nodes.filter(function (o) { return o.s.z <= 0; });
    var font = getComputedStyle(doc.body).fontFamily, taken = [];
    function name(o, lit) {  // away from the hub, never across it; on a phone inside the edge and never over another name
      if (phone && over && over.s) return;  // the one that was tapped is named in full
      g.font = "500 " + (phone ? 11 : 12) + "px " + font; g.textAlign = "center";
      var text = phone && o.name.length > 18 ? o.name.slice(0, 17) + "\u2026" : o.name, half = g.measureText(text).width / 2, x = o.s.x, y = o.s.y < hub.y ? o.s.y - 22 * o.s.k : o.s.y + 30 * o.s.k;
      if (phone) {
        x = Math.max(half + 8, Math.min(W - half - 8, x));
        if (taken.some(function (b) { return Math.abs(b[0] - x) < b[2] + half + 6 && Math.abs(b[1] - y) < 14; })) return;
        taken.push([x, y, half]);
      }
      g.globalAlpha = lit ? 1 : (phone ? 0.8 : 0.62) * Math.min(1, o.s.k); g.fillStyle = C.fg; g.fillText(text, x, y);
    }
    function node(o) {
      var lit = o === over, c = !o.on ? C.muted : o.kind === "team" ? C.info : o.busy ? C.ok : C.accent, a = (o.on ? 0.95 : 0.4) * Math.min(1, 0.5 + o.s.k * 0.5);
      dot(o.s, o.size * o.s.k * (lit ? 1.35 : 1), c, a, o.on ? (lit ? 6 : 4) : 0);
      (o.members || []).forEach(function (m, i) {
        var b = 2 * Math.PI * i / o.members.length + t * (m.state === "busy" ? 0.5 : 0.12), r = 0.15;
        var p = place([o.w[0] + Math.cos(b) * r, o.w[1] + Math.sin(b) * r * 0.55, o.w[2] + Math.sin(b) * r]);
        dot(p, 2.3 * p.k, m.state === "off" ? C.muted : m.state === "busy" ? C.ok : C.accent, m.state === "off" ? 0.4 : 0.95, m.state === "busy" ? 4 : 0);
      });
      if (o.kind === "team") name(o, lit);
    }
    back.forEach(node);
    ball.forEach(function (b) { var p = place([b[0] * 0.3 * breath, b[1] * 0.3 * breath, b[2] * 0.3 * breath]); dot(p, 1.25 * p.k, C.accent, p.z < 0 ? 0.95 : 0.22); });
    (D ? D.ways : []).forEach(function (w) {
      var a = at[w.from], b = at[w.to]; if (!a || !b) return;
      var p = a.w || [0, 0, 0], q = b.w || [0, 0, 0], m = mid(p, q); g.strokeStyle = C.info; g.lineWidth = Math.min(2, 0.6 + w.n / 12); g.globalAlpha = 0.24; g.beginPath();
      for (var i = 0; i <= 20; i++) { var s = place(along(p, m, q, i / 20)); if (i) g.lineTo(s.x, s.y); else g.moveTo(s.x, s.y); }
      g.stroke();
    });
    sparks.forEach(function (s) {
      var a = at[s.from], b = at[s.to]; if (!a || !b) return;
      var p = a.w || [0, 0, 0], q = b.w || [0, 0, 0], u = (t - s.t0) / s.len; if (u < 0 || u > 1) return;
      for (var i = 0; i < 5; i++) { var v = u - i * 0.025; if (v > 0) dot(place(along(p, mid(p, q), q, v)), 2.4 - i * 0.35, C.info, 0.95 - i * 0.18, i ? 0 : 5); }
    });
    front.forEach(node);
    g.globalAlpha = 1;
    if (over && over.s) { tip.hidden = false; tip.classList.toggle("pick", over === picked); var words = over.name + " · " + over.note + (over === picked ? " · Open" : ""); if (tip.textContent !== words) tip.textContent = words;
      var w = tip.offsetWidth / 2 + 8; tip.style.left = Math.max(w, Math.min(W - w, over.s.x)) + "px"; tip.style.top = (over !== picked ? Math.max(40, over.s.y - 6) : over.s.y < H * 0.6 ? over.s.y + 72 : over.s.y - 6) + "px";  // a tapped one high up is named under it: the greeting stands above
    } else tip.hidden = true;
  }

  function send(t) {  /* as many lights as there was talk, never a storm */
    sparks = sparks.filter(function (s) { return t < s.t0 + s.len; });
    if (!D || !D.ways.length || sparks.length > 10) return;
    var all = D.ways.reduce(function (n, w) { return n + w.n; }, 0); if (Math.random() > Math.min(0.09, 0.012 + all / 900)) return;
    var x = Math.random() * all, w = D.ways[0]; for (var i = 0; i < D.ways.length; i++) { x -= D.ways[i].n; if (x <= 0) { w = D.ways[i]; break; } }
    sparks.push({ from: w.from, to: w.to, t0: t, len: 1.5 + Math.random() });
  }
  function frame(ms) {
    raf = 0; if (gone || off() || !seen || doc.hidden) return;
    if (ms - last >= 32) {
      var dt = Math.min(0.1, (ms - last) / 1000); last = ms; if (!drag && !over) { turn += speed * dt; drift += dt; }  // what he points at or tapped holds still, and its name with it
      send(ms / 1000); draw(ms / 1000);
    }
    raf = requestAnimationFrame(frame);
  }
  function wake() { if (gone || off()) return; if (still.matches) { draw(1); return; } if (!raf) raf = requestAnimationFrame(frame); }

  function load() {
    if (gone || off() || doc.hidden) return;
    fetch("/dashboard/home-next/map.json", { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : null; }).then(function (d) { if (d && !gone) { build(d); if (still.matches) draw(1); } }).catch(function () {});
  }
  function hit(e) {
    var r = canvas.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top, best = null, far = e.pointerType === "touch" ? 30 : 20;
    nodes.forEach(function (o) { if (!o.s) return; var d = Math.hypot(o.s.x - x, o.s.y - y); if (d < far) { far = d; best = o; } });
    return best;
  }
  canvas.addEventListener("pointerdown", function (e) { drag = { x: e.clientX, y: e.clientY, turn: turn, tilt: tilt, far: 0, on: hit(e) }; canvas.setPointerCapture(e.pointerId); canvas.classList.add("drag"); });
  canvas.addEventListener("pointermove", function (e) {
    if (drag) { var dx = e.clientX - drag.x, dy = e.clientY - drag.y; drag.far = Math.max(drag.far, Math.hypot(dx, dy)); turn = drag.turn - dx * 0.006; tilt = Math.max(-1.1, Math.min(0.2, drag.tilt - dy * 0.004)); }
    else { over = hit(e); canvas.classList.toggle("over", !!over); }
    if (still.matches) draw(1);
  });
  canvas.addEventListener("pointerup", function (e) { var d = drag; drag = null; canvas.classList.remove("drag"); if (!d || d.far >= 6) return;
    if (e.pointerType !== "touch") { if (d.on) location.assign(d.on.href); return; }
    // a finger cannot hover: the first tap says who it is, the next one (on it, or on its name) opens it, a tap beside it puts it away
    if (d.on && d.on === picked) { location.assign(d.on.href); return; }
    picked = over = d.on; if (still.matches) draw(1);
  });
  canvas.addEventListener("pointercancel", function () { drag = null; canvas.classList.remove("drag"); });
  canvas.addEventListener("pointerleave", function (e) { if (e.pointerType === "touch") return; over = null; if (still.matches) draw(1); });

  // a new size empties the canvas: drawn again at once, or it would blink
  var watch = window.ResizeObserver ? new ResizeObserver(function () { if (!off()) { size(); draw(last / 1000); wake(); } }) : null; if (watch) watch.observe(box);
  var eye = window.IntersectionObserver ? new IntersectionObserver(function (x) { seen = x[x.length - 1].isIntersecting; if (seen) wake(); }) : null; if (eye) eye.observe(box);
  function back() { if (!doc.hidden) { load(); wake(); } }
  function theme() { colours(); wake(); }
  var skin = new MutationObserver(theme); skin.observe(doc.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  var light = window.matchMedia("(prefers-color-scheme: light)"); light.addEventListener("change", theme);
  doc.addEventListener("visibilitychange", back);
  doc.addEventListener("hub:leave", function bye() { gone = true; cancelAnimationFrame(raf); clearInterval(timer); if (watch) watch.disconnect(); if (eye) eye.disconnect(); skin.disconnect(); light.removeEventListener("change", theme); doc.removeEventListener("visibilitychange", back); doc.removeEventListener("hub:leave", bye); });
  timer = setInterval(load, 20000);
  show();
})();
