(function () {
  "use strict";
  var S = window.SAMPLE, K = window.K, el = K.el, doc = document, box = doc.getElementById("town"), labels = doc.getElementById("labels"), rows = {}, tags = {}, over = null, town = null;
  function words(n) { return n ? K.num(n) + (n === 1 ? " door is" : " doors are") + " waiting for you." : "Nobody is waiting for you."; }
  doc.getElementById("talk").append(K.talk()); doc.getElementById("p-pad").append(K.pad()); doc.getElementById("p-teams").append(K.teams()); doc.getElementById("p-today").append(K.coming(), K.plan(), K.news());
  var tabs = doc.getElementById("tabs"); [["needs", "Needs you"], ["pad", "Scratch pad"], ["teams", "Teams"], ["today", "Today"]].forEach(function (t, i) { var b = el("button", "", t[1]); b.type = "button"; b.setAttribute("role", "tab"); b.setAttribute("aria-controls", "p-" + t[0]); b.setAttribute("aria-selected", i === 0); b.onclick = function () { [].forEach.call(tabs.children, function (x) { var on = x === b; x.setAttribute("aria-selected", on); doc.getElementById(x.getAttribute("aria-controls")).hidden = !on; }); }; tabs.append(b); });
  doc.getElementById("date").textContent = S.date;
  function hover(id) { if (over === id) return; [over, id].forEach(function (x, on) { if (!x) return; [rows[x], tags[x]].forEach(function (e) { if (e) e.classList.toggle("over", !!on); }); }); over = id; if (town) town.wake(); }
  function button(p, cls) { var b = el("button", cls); b.type = "button"; b.onclick = function () { K.open(p.id); }; b.onpointerenter = function () { hover(p.id); }; b.onpointerleave = function () { hover(null); }; return b; }
  function list() {
    var needs = doc.getElementById("needs"), rest = doc.getElementById("rest"); needs.textContent = rest.textContent = ""; rows = {}; doc.getElementById("say").textContent = words(S.needs.length);
    S.needs.forEach(function (n) { var p = K.project(n.project), b = button(p), li = el("li"); b.onclick = function () { K.open(p.id, n); }; rows[p.id] = rows[p.id] || b; b.append(el("strong", "", n.title), el("small", "", p.name + " · about " + n.min + " min" + (n.due ? " · due " + n.due : ""))); li.append(b); needs.append(li); });
    S.projects.filter(function (p) { return !K.need(p.id); }).forEach(function (p) { var b = rows[p.id] = button(p), li = el("li"); b.className = "row"; b.append(el("span", "", p.name), el("small", "", p.done === p.total ? "Done" : p.working ? p.working + " at work" : p.done + " of " + p.total)); li.append(b); rest.append(li); }); doc.getElementById("h-rest").hidden = !rest.children.length;
  }
  function tag() { labels.textContent = ""; tags = {}; var waiting = S.needs.slice(0, 7).map(function (n) { return n.project; }); S.projects.filter(function (p) { return S.projects.length < 13 || waiting.indexOf(p.id) >= 0; }).forEach(function (p) { var b = tags[p.id] = button(p, K.need(p.id) ? "need" : ""); b.textContent = p.name; labels.append(b); }); }

  function street() {
    var s = el("div", "street"); S.projects.forEach(function (p) { var b = button(p, K.need(p.id) ? "need" : ""); b.setAttribute("aria-label", p.name + ", " + p.done + " of " + p.total + " done"); for (var i = 0; i < p.total; i++) b.append(el("i", i < p.done ? "on" : "")); s.append(b); });
    var old = box.querySelector(".street"); if (old) old.replaceWith(s); else box.append(s);
  }

  function build(T) {
    var canvas = el("canvas"), g; try { g = new T.WebGLRenderer({ canvas: canvas, antialias: true, alpha: true, powerPreference: "low-power" }); } catch (e) { street(); return; }
    canvas.setAttribute("aria-hidden", "true"); box.insertBefore(canvas, labels); tag(); g.shadowMap.enabled = true; g.setPixelRatio(Math.min(2, devicePixelRatio || 1));
    var scene = new T.Scene(), cam = new T.OrthographicCamera(-1, 1, 1, -1, 0.1, 400), sun = new T.DirectionalLight(0xffffff, 2.2), sky = new T.HemisphereLight(0xffffff, 0x8088a0, 1.5), ray = new T.Raycaster(), dot = new T.Object3D(), c = new T.Color(), v = new T.Vector3();
    sun.position.set(6, 11, 4); sun.castShadow = true; sun.shadow.mapSize.set(2048, 2048); sun.shadow.radius = 5; scene.add(sun, sky);
    var FLOOR = 0.3, W = 1.25, GAP = 2.15, turn = 0.72, vel = 0, size = { w: 0, h: 0 }, start = 0, floors = [], people = [], house = {};
    var used = S.domains.filter(function (d) { return S.projects.some(function (p) { return p.domain === d.id; }); }), side = Math.max(S.projects.length > 1 ? 2 : 1, Math.ceil(Math.sqrt(Math.max.apply(null, used.map(function (d) { return S.projects.filter(function (p) { return p.domain === d.id; }).length; }))))), plateW = side * GAP + 0.5, step = used.length > 1 ? plateW / 2 + 0.28 : 0, R = (step + plateW / 2) * 1.42;
    used.forEach(function (d, i) { // the highest house stands at the back
      var x = (i % 2 ? 1 : -1) * step, z = (i < 2 ? -1 : 1) * step, plate = new T.Mesh(new T.BoxGeometry(plateW, 0.16, plateW), new T.MeshLambertMaterial()), cells = []; plate.position.set(x, -0.08, z); plate.receiveShadow = true; plate.userData.ground = true; scene.add(plate);
      for (var r = 0; r < side; r++) for (var q = 0; q < side; q++) cells.push([q - (side - 1) / 2, r - (side - 1) / 2]); cells.sort(function (m, n) { return m[0] + m[1] - n[0] - n[1]; });
      S.projects.filter(function (p) { return p.domain === d.id; }).sort(function (m, n) { return n.total - m.total; }).forEach(function (p, k) { var h = house[p.id] = { x: x + cells[k][0] * GAP, z: z + cells[k][1] * GAP, p: p }; for (var f = 0; f < p.total; f++) floors.push({ p: p, f: f }); for (var w = 0; w < Math.min(3, p.working); w++) people.push([h.x - 0.5 + w * 0.42, h.z + 0.86]); });
    });
    ["left", "bottom"].forEach(function (k) { sun.shadow.camera[k] = -R; }); ["right", "top"].forEach(function (k) { sun.shadow.camera[k] = R; }); sun.position.multiplyScalar(R / 7); sun.shadow.camera.far = R * 6;
    var balls = new T.InstancedMesh(new T.BoxGeometry(0.24, 0.36, 0.24), new T.MeshLambertMaterial(), Math.max(1, people.length)); balls.castShadow = true; people.forEach(function (a, i) { dot.position.set(a[0], 0.18, a[1]); dot.updateMatrix(); balls.setMatrixAt(i, dot.matrix); }); balls.count = people.length; scene.add(balls);
    var mesh = new T.InstancedMesh(new T.BoxGeometry(1, 1, 1), new T.MeshLambertMaterial(), floors.length); mesh.castShadow = mesh.receiveShadow = true; scene.add(mesh);
    function paint() {
      scene.children.forEach(function (o) { if (o.userData.ground) o.material.color.set(K.css("s2")); }); sky.intensity = doc.documentElement.dataset.theme === "dark" ? 1.3 : 2; sun.intensity = doc.documentElement.dataset.theme === "dark" ? 1.7 : 2.1;
      var on = K.css("accent"), ok = K.css("ok"), open = K.css("s3"), warn = "#f5a524"; balls.material.color.set(K.css("fg"));
      floors.forEach(function (x, i) { var top = x.f === x.p.total - 1, lit = x.p.id === over; c.set(top && K.need(x.p.id) ? warn : x.f < x.p.done ? (x.p.done === x.p.total ? ok : on) : open); if (lit) c.offsetHSL(0, 0, 0.07); mesh.setColorAt(i, c); }); mesh.instanceColor.needsUpdate = true;
    }
    function pose(t) { // the floors go up once, one after another; afterwards nothing moves by itself
      var busy = false; floors.forEach(function (x, i) { var h = house[x.p.id], u = K.still.matches ? 1 : Math.max(0, Math.min(1, (t - start - x.f * 45 - (h.x + h.z + 2 * R) * 18) / 380)), e = 1 - Math.pow(1 - u, 3); if (u < 1) busy = true;
        var solid = x.f < x.p.done, w = W * (solid ? 1 : 0.86); dot.position.set(h.x, x.f * FLOOR + FLOOR / 2 + (1 - e) * 1.6, h.z); dot.scale.set(w * Math.max(e, 0.001), FLOOR * 0.86 * Math.max(e, 0.001), w * Math.max(e, 0.001)); dot.updateMatrix(); mesh.setMatrixAt(i, dot.matrix); });
      mesh.instanceMatrix.needsUpdate = true; return busy;
    }
    function fit() {
      var r = box.getBoundingClientRect(); size.w = r.width; size.h = r.height; g.setSize(r.width, r.height, false); var half = Math.max(R * 0.68 + 1.1, (R + 0.6) * r.height / r.width); cam.top = half; cam.bottom = -half; cam.right = half * r.width / r.height; cam.left = -cam.right; cam.updateProjectionMatrix(); wake();
    }
    var posed = false, placed = {};
    function place() { // the names are ordinary buttons over the picture: readable, and reachable by keyboard
      var all = S.projects.filter(function (p) { return tags[p.id]; }).map(function (p) { var h = house[p.id], n = !!K.need(p.id); v.set(h.x, n ? p.total * FLOOR + 0.15 : 0, h.z); if (!n) { v.x += Math.sin(turn) * 1.0; v.z += Math.cos(turn) * 1.0; } v.project(cam); var b = tags[p.id], w = b.offsetWidth; return { b: b, n: n, x: (v.x + 1) / 2 * size.w - w / 2, y: (1 - v.y) / 2 * size.h + (n ? -42 : 2), w: w }; });
      all.sort(function (a, b) { return b.n - a.n || a.y - b.y; }).forEach(function (a, i) { for (var k = 0; k < i; k++) { var o = all[k]; if (Math.abs(a.y - o.y) < 27 && a.x < o.x + o.w + 4 && o.x < a.x + a.w + 4) { a.y = o.y + 28; k = -1; if (a.y > size.h) break; } } a.b.style.transform = "translate(" + Math.max(6, Math.min(size.w - a.w - 6, a.x)).toFixed(1) + "px," + a.y.toFixed(1) + "px)"; });
    }
    var wake = K.loop(box, 60, function (t) {
      if (!start) start = t; if (!posed) posed = !pose(t); paint(); if (!held) { turn += vel; vel *= 0.92; if (Math.abs(vel) < 0.0004) vel = 0; }
      cam.position.set(Math.sin(turn) * 2 * R, 1.6 * R, Math.cos(turn) * 2 * R); cam.lookAt(0, 0.9, 0); cam.updateMatrixWorld(); g.render(scene, cam); place(); return !posed || vel !== 0 || held;
    });
    var held = false, px = 0, moved = 0;
    function hit(e) { var r = canvas.getBoundingClientRect(); ray.setFromCamera(new T.Vector2((e.clientX - r.left) / r.width * 2 - 1, 1 - (e.clientY - r.top) / r.height * 2), cam); var h = ray.intersectObject(mesh)[0]; return h ? floors[h.instanceId].p.id : null; }
    canvas.addEventListener("pointerdown", function (e) { held = true; moved = 0; px = e.clientX; canvas.setPointerCapture(e.pointerId); canvas.classList.add("held"); wake(); });
    canvas.addEventListener("pointermove", function (e) { if (held) { var d = e.clientX - px; px = e.clientX; moved += Math.abs(d); turn -= d * 0.006; vel = -d * 0.006; wake(); } else { var id = hit(e); hover(id); canvas.classList.toggle("on", !!id); } });
    function up(e) { if (!held) return; held = false; canvas.classList.remove("held"); if (moved < 5 && e.type === "pointerup") { vel = 0; var id = hit(e); if (id) K.open(id); } wake(); } canvas.addEventListener("pointerup", up); canvas.addEventListener("pointercancel", up); canvas.addEventListener("pointerleave", function () { hover(null); });
    new ResizeObserver(fit).observe(box); town = { wake: wake, changed: function () { tag(); wake(); } }; doc.addEventListener("themed", wake);
  }

  list();
  doc.addEventListener("changed", function () { list(); if (town) town.changed(); else street(); });
  // a phone never fetches the 3D library
  if (K.phone.matches) street(); else { var s = el("script"); s.src = "vendor/three-0.188.0.parts.min.js"; s.onload = function () { build(window.T); }; s.onerror = street; doc.head.append(s); }
})();
