/* TASK-131: the Brain tab's live knowledge graph (3D / 2D). Vanilla JS, no build step; 3d-force-graph and force-graph are vendored in
   ./vendor (see VENDOR.md). Everything shown is a POINTER (title, type, domain, tags, modified time, Drive link): note text never
   reaches this page. All text is rendered with textContent (or escaped for the library's tooltip); no inline styles (CSP). */
(function () {
  "use strict";
  var root = document.getElementById("bv");
  if (!root) return;
  var $ = function (id) { return document.getElementById(id); };
  var el = { canvas: $("bv-canvas"), labels: $("bv-labels"), stage: $("bv-stage"), msg: $("bv-msg"), card: $("bv-card"), chips: $("bv-chips"),
    legend: $("bv-legend"), status: $("bv-status-text"), live: $("bv-live"), panel: $("bv-panel"), body: root.querySelector(".bv-body") };
  var reduced = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  var phone = window.matchMedia && matchMedia("(max-width: 900px)").matches;
  var store = { get: function (k) { try { return localStorage.getItem("bv." + k); } catch (e) { return null; } },
    set: function (k, v) { try { localStorage.setItem("bv." + k, v); } catch (e) { /* private mode */ } } };

  var S = {
    mode: store.get("mode") || (phone ? "2d" : "3d"), colorBy: store.get("color") || "domain", sizeByLinks: true, hideOrphans: false, showStubs: true,
    off: { domain: {}, type: {} }, nodes: [], byId: {}, edges: [], adj: {}, sel: null, hits: null, glow: {}, ghosts: [], view: null,
    truncated: null, counts: null, updatedAt: null, fitted: false, centroids: [], labelNodes: [], rotateTimer: null,
  };
  if (S.mode !== "2d" && S.mode !== "3d") S.mode = "3d";
  if (S.colorBy !== "type") S.colorBy = "domain";

  // ------------------------------------------------------------------ small helpers
  function h(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function esc(s) { return String(s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function css(n) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); }
  function top(d) { var s = (d || "").split("/")[0]; return s || "inbox"; }
  function ago(iso) {
    if (!iso) return "";
    var s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
    if (isNaN(s)) return "";
    if (s < 90) return Math.round(s) + " s"; if (s < 5400) return Math.round(s / 60) + " m";
    if (s < 172800) return Math.round(s / 3600) + " h"; return Math.round(s / 86400) + " d";
  }
  function hash(str) { var x = 2166136261; for (var i = 0; i < str.length; i++) { x ^= str.charCodeAt(i); x = Math.imul(x, 16777619); } return x >>> 0; }
  function isLight() { var bg = css("--bg").replace("#", ""); if (bg.length === 6) { var v = parseInt(bg, 16); return (((v >> 16) & 255) * 0.3 + ((v >> 8) & 255) * 0.59 + (v & 255) * 0.11) > 140; } return false; }
  function hsl2rgb(hh, ss, ll) {
    ss /= 100; ll /= 100; var k = function (n) { return (n + hh / 30) % 12; }, a = ss * Math.min(ll, 1 - ll);
    var f = function (n) { return ll - a * Math.max(-1, Math.min(k(n) - 3, Math.min(9 - k(n), 1))); };
    return [Math.round(255 * f(0)), Math.round(255 * f(8)), Math.round(255 * f(4))];
  }
  // a curated, colour-blind-friendly palette: the biggest groups get the most distinct colours; a key keeps its colour for the session
  var PAL = [[86, 180, 233], [240, 160, 20], [40, 190, 130], [214, 110, 170], [235, 100, 60], [100, 130, 240], [235, 220, 70], [160, 110, 210], [70, 200, 200], [200, 90, 100], [150, 175, 90], [225, 150, 110], [120, 150, 175], [190, 190, 200]];
  var palCache = {}, palIdx = {}, palNext = 0;
  function pal(key) {
    if (palIdx[key] == null) palIdx[key] = palNext++;
    var ck = (isLight() ? "L" : "D") + key;
    if (!palCache[ck]) {
      var i = palIdx[key], base = i < PAL.length ? PAL[i] : hsl2rgb((hash(key) * 137.508) % 360, 65, 60);
      palCache[ck] = isLight() ? [Math.round(base[0] * 0.72), Math.round(base[1] * 0.72), Math.round(base[2] * 0.72)] : base;
    }
    return palCache[ck];
  }
  function primeColors() {   // biggest domains and types first, so they get the first (most distinct) colours
    [function (n) { return top(n.domain); }, function (n) { return n.type || "note"; }].forEach(function (kf) { counts(kf).forEach(function (kv) { pal(kv[0]); }); });
  }
  function rgb(a, alpha) { return alpha == null || alpha >= 1 ? "rgb(" + a[0] + "," + a[1] + "," + a[2] + ")" : "rgba(" + a[0] + "," + a[1] + "," + a[2] + "," + alpha + ")"; }
  function hex2rgb(c) { c = (c || "").trim(); if (c[0] === "#" && c.length === 7) { var v = parseInt(c.slice(1), 16); return [(v >> 16) & 255, (v >> 8) & 255, v & 255]; } return [200, 160, 60]; }
  function keyOf(n) { return S.colorBy === "type" ? n.type || "note" : top(n.domain); }
  function baseRGB(n) { return n.stub ? hex2rgb(css("--warn")) : pal(keyOf(n)); }
  function setVar(node, v) { node.style.setProperty("--c", v); }

  // ------------------------------------------------------------------ data
  function edgeKey(e) { return e.s + "\u0001" + e.t + "\u0001" + e.rel + "\u0001" + (e.kind || ""); }
  function degrees() {
    S.nodes.forEach(function (n) { n.deg = 0; }); S.adj = {};
    S.edges.forEach(function (e) {
      var a = S.byId[e.s], b = S.byId[e.t]; if (!a || !b) return;
      a.deg++; b.deg++;
      (S.adj[e.s] = S.adj[e.s] || { out: [], in: [] }).out.push(e.t);
      (S.adj[e.t] = S.adj[e.t] || { out: [], in: [] }).in.push(e.s);
    });
  }
  function ingest(g) {
    var old = S.byId, byId = {}, nodes = [];
    g.nodes.forEach(function (n) { var o = old[n.id]; var node = o ? Object.assign(o, n) : Object.assign({}, n); byId[n.id] = node; nodes.push(node); });
    S.byId = byId; S.nodes = nodes; S.edges = g.edges.slice(); S.truncated = g.truncated; S.counts = g.counts;
    degrees(); primeColors();
  }
  function visible(n) {
    if (n.stub) return S.showStubs && (S.adj[n.id] ? S.adj[n.id].in.some(function (i) { var m = S.byId[i]; return m && visible(m); }) : false);
    if (S.off.domain[top(n.domain)] || S.off.type[n.type || "note"]) return false;
    if (S.hideOrphans && n.deg === 0) return false;
    return true;
  }
  function graphData() {
    var vis = {}, nodes = S.nodes.filter(function (n) { var v = n.stub ? false : visible(n); if (v) vis[n.id] = 1; return v; });
    S.nodes.forEach(function (n) { if (n.stub && visible(n)) { vis[n.id] = 1; nodes.push(n); } });
    var links = [];
    S.edges.forEach(function (e) { if (vis[e.s] && vis[e.t]) links.push({ source: e.s, target: e.t, rel: e.rel }); });
    S.visIds = vis;
    return { nodes: nodes, links: links };
  }
  function nbrs(id) { var a = S.adj[id]; return a ? a.out.concat(a.in) : []; }

  // ------------------------------------------------------------------ colors / sizes (functions given to the library)
  function dimmed() { return S.sel || (S.hits && Object.keys(S.hits).length); }
  function inFocus(n) {
    if (S.sel) { if (n.id === S.sel) return true; return nbrs(S.sel).indexOf(n.id) >= 0; }
    if (S.hits && Object.keys(S.hits).length) return !!S.hits[n.id];
    return true;
  }
  function nodeColor(n) { var c = baseRGB(n); return dimmed() && !inFocus(n) ? rgb(c, 0.16) : rgb(c); }
  function nodeVal(n) {
    var d = S.sizeByLinks ? 1 + Math.sqrt(n.deg || 0) * 1.5 : 2.2;
    if (n.stub) d = 1.1;
    if (S.hits && S.hits[n.id]) d += 2.5; if (S.sel === n.id) d += 2;
    return d;
  }
  function linkColor(l) {
    var s = typeof l.source === "object" ? l.source.id : l.source, t = typeof l.target === "object" ? l.target.id : l.target;
    var light = isLight(), focus = S.sel && (s === S.sel || t === S.sel);
    if (focus) return rgb(hex2rgb(css("--accent")), 0.95);
    if (dimmed()) return light ? "rgba(20,25,40,0.05)" : "rgba(255,255,255,0.04)";
    var typed = l.rel && l.rel !== "LINKS_TO";
    if (typed) return rgb(hex2rgb(css("--accent")), light ? 0.45 : 0.5);
    return light ? "rgba(20,25,40,0.20)" : "rgba(190,200,230,0.20)";
  }
  function linkWidth(l) { var s = typeof l.source === "object" ? l.source.id : l.source, t = typeof l.target === "object" ? l.target.id : l.target; return S.sel && (s === S.sel || t === S.sel) ? 1.6 : (l.rel && l.rel !== "LINKS_TO" ? 0.9 : 0.35); }
  function tip(n) {
    var meta = n.stub ? "unresolved link · " + (n.referrers || 0) + " note" + (n.referrers === 1 ? "" : "s") : esc(n.type) + (n.domain ? " · " + esc(n.domain) : "");
    return '<div class="bv-tip"><b>' + esc(n.title) + "</b><small>" + meta + (n.deg ? " · " + n.deg + " link" + (n.deg === 1 ? "" : "s") : "") + "</small></div>";
  }

  // ------------------------------------------------------------------ the two viewers
  var clusterNodes = [];
  function clusterForce(strength) {
    function f(alpha) {
      var c = {}, i, n, k;
      for (i = 0; i < clusterNodes.length; i++) { n = clusterNodes[i]; if (n.x == null) continue; k = n.stub ? "\u0000" : top(n.domain);
        var a = c[k] || (c[k] = { x: 0, y: 0, z: 0, n: 0 }); a.x += n.x; a.y += n.y; a.z += n.z || 0; a.n++; }
      for (i = 0; i < clusterNodes.length; i++) { n = clusterNodes[i]; if (n.x == null || n.stub) continue; var m = c[top(n.domain)]; if (!m || m.n < 3) continue;
        var s = strength * alpha; n.vx += (m.x / m.n - n.x) * s; n.vy += (m.y / m.n - n.y) * s; if (S.mode === "3d") n.vz += (m.z / m.n - (n.z || 0)) * s; }
    }
    f.initialize = function (ns) { clusterNodes = ns; };
    return f;
  }
  function size() { var r = el.stage.getBoundingClientRect(); return { w: Math.max(200, Math.round(r.width)), h: Math.max(200, Math.round(r.height)) }; }
  function destroyView() {
    if (S.view) { try { if (S.view._destructor) S.view._destructor(); } catch (e) { /* ignore */ } }
    S.view = null; el.canvas.textContent = "";
  }
  function makeView(mode) {
    destroyView();
    var d = size(), g;
    if (mode === "3d") {
      if (!window.ForceGraph3D) throw new Error("3D library missing");
      g = new window.ForceGraph3D(el.canvas, { controlType: "orbit", rendererConfig: { antialias: true, alpha: true, powerPreference: "high-performance" } })
        .backgroundColor("rgba(0,0,0,0)").showNavInfo(false).nodeResolution(8).nodeOpacity(0.95).linkOpacity(1).linkDirectionalParticles(0);
      g.warmupTicks(25).cooldownTicks(220).d3VelocityDecay(0.32);
    } else {
      if (!window.ForceGraph) throw new Error("2D library missing");
      g = new window.ForceGraph(el.canvas).backgroundColor("rgba(0,0,0,0)").nodeRelSize(1.8).linkDirectionalParticles(0);
      g.warmupTicks(25).cooldownTicks(260).d3VelocityDecay(0.3);
    }
    g.width(d.w).height(d.h).nodeId("id").nodeLabel(tip).nodeColor(nodeColor).nodeVal(nodeVal).linkColor(linkColor).linkWidth(linkWidth)
      .onNodeClick(function (n) { select(n.id, true); })
      .onBackgroundClick(function () { select(null); })
      .onEngineStop(function () { if (!S.fitted) { S.fitted = true; fit(700); } });
    try { g.d3Force("charge").strength(mode === "3d" ? -26 : -22); g.d3Force("link").distance(function (l) { return l.rel && l.rel !== "LINKS_TO" ? 22 : 34; }); } catch (e) { /* defaults */ }
    g.d3Force("cluster", clusterForce(0.09));
    S.view = g;
    if (mode === "3d") setupRotate();
    return g;
  }
  function setupRotate() {
    var c = S.view && S.view.controls && S.view.controls();
    if (!c || reduced) return; // prefers-reduced-motion: no auto-rotate
    c.autoRotate = true; c.autoRotateSpeed = 0.35;
    c.addEventListener("start", function () { c.autoRotate = false; clearTimeout(S.rotateTimer); S.rotateTimer = setTimeout(function () { if (S.mode === "3d" && !S.sel) c.autoRotate = true; }, 25000); });
  }
  function push() {
    if (!S.view) return;
    var data = graphData();
    S.view.graphData(data);
    S.labelNodes = data.nodes.slice().filter(function (n) { return !n.stub; }).sort(function (a, b) { return (b.deg || 0) - (a.deg || 0); }).slice(0, phone ? 14 : (S.mode === "3d" ? 22 : 30));
    chips(); legend(); status();
  }
  function refreshStyle() { if (!S.view) return; S.view.nodeColor(nodeColor).nodeVal(nodeVal).linkColor(linkColor).linkWidth(linkWidth); }
  function fit(ms) { if (!S.view) return; try { S.view.zoomToFit(ms || 600, phone ? 24 : 36, function (n) { return n.deg > 0; }); } catch (e) { /* not ready */ } }
  function flyTo(n) {
    if (!S.view || n.x == null) return;
    if (S.mode === "3d") {
      var dist = 230, m = Math.hypot(n.x, n.y, n.z || 0) || 1, r = 1 + dist / m;
      S.view.cameraPosition(m < 1 ? { x: 0, y: 0, z: dist } : { x: n.x * r, y: n.y * r, z: (n.z || 0) * r }, n, 900);
      var c = S.view.controls && S.view.controls(); if (c) c.autoRotate = false;
    } else { S.view.centerAt(n.x, n.y, 600); S.view.zoom(Math.max(S.view.zoom(), 2.4), 600); }
  }
  function setMode(mode) {
    if (mode === S.mode && S.view) return;
    S.mode = mode; store.set("mode", mode); S.fitted = false;
    $("bv-3d").setAttribute("aria-pressed", mode === "3d"); $("bv-2d").setAttribute("aria-pressed", mode === "2d");
    try { makeView(mode); } catch (e) { S.mode = mode === "3d" ? "2d" : "3d"; fail("The " + mode.toUpperCase() + " view is not available here (WebGL?). Showing " + S.mode.toUpperCase() + "."); makeView(S.mode); $("bv-3d").setAttribute("aria-pressed", S.mode === "3d"); $("bv-2d").setAttribute("aria-pressed", S.mode === "2d"); }
    push(); setTimeout(function () { if (!S.fitted) { S.fitted = true; fit(500); } }, 1800);
  }

  // ------------------------------------------------------------------ chips, legend, status
  function counts(keyFn, filt) { var c = {}; S.nodes.forEach(function (n) { if (n.stub) return; var k = keyFn(n); c[k] = (c[k] || 0) + 1; }); return Object.keys(c).sort(function (a, b) { return c[b] - c[a] || (a < b ? -1 : 1); }).map(function (k) { return [k, c[k]]; }); }
  function chips() {
    el.chips.textContent = "";
    counts(function (n) { return top(n.domain); }).slice(0, 14).forEach(function (kv) {
      var b = h("button", "bv-chip"); b.type = "button"; b.setAttribute("aria-pressed", S.off.domain[kv[0]] ? "false" : "true"); b.title = "Show or hide the " + kv[0] + " domain";
      var i = h("i"); setVar(i, rgb(pal(kv[0]))); b.appendChild(i); b.appendChild(document.createTextNode(kv[0] + " ")); b.appendChild(h("small", "", String(kv[1])));
      b.addEventListener("click", function () { S.off.domain[kv[0]] = !S.off.domain[kv[0]]; push(); refreshStyle(); });
      el.chips.appendChild(b);
    });
  }
  function legend() {
    el.legend.textContent = "";
    var items = S.colorBy === "type" ? counts(function (n) { return n.type || "note"; }) : counts(function (n) { return top(n.domain); });
    items.slice(0, 9).forEach(function (kv) { var s = h("span"); var i = h("i"); setVar(i, rgb(pal(kv[0]))); s.appendChild(i); s.appendChild(document.createTextNode(kv[0])); el.legend.appendChild(s); });
    if (S.nodes.some(function (n) { return n.stub; })) { var s = h("span"); var i = h("i"); setVar(i, rgb(hex2rgb(css("--warn")))); s.appendChild(i); s.appendChild(document.createTextNode("unresolved link")); el.legend.appendChild(s); }
  }
  function status() {
    var c = S.counts || {}, t = (c.notes != null ? c.notes : S.nodes.filter(function (n) { return !n.stub; }).length) + " notes · " + (c.edges != null ? c.edges : S.edges.length) + " links";
    if (c.stubs) t += " · " + c.stubs + " unresolved";
    if (S.truncated && S.truncated.nodes) t += " · first " + S.nodes.filter(function (n) { return !n.stub; }).length + " shown (capped)";
    if (S.updatedAt) t += " · updated " + (ago(S.updatedAt) || "now") + " ago";
    el.status.textContent = t;
  }

  // ------------------------------------------------------------------ selection and the detail card
  function select(id, fly) {
    S.sel = id && S.byId[id] ? id : null;
    refreshStyle();
    if (!S.sel) { el.card.hidden = true; return; }
    var n = S.byId[S.sel]; reveal(n); card(n); if (fly) flyTo(n);
  }
  function reveal(n) {
    var changed = false;
    if (n.stub) { if (!S.showStubs) { S.showStubs = true; $("bv-stubs").setAttribute("aria-pressed", "true"); changed = true; } }
    else { if (S.off.domain[top(n.domain)]) { S.off.domain[top(n.domain)] = false; changed = true; } if (S.off.type[n.type || "note"]) { S.off.type[n.type || "note"] = false; changed = true; } if (S.hideOrphans && n.deg === 0) { S.hideOrphans = false; $("bv-orphans").setAttribute("aria-pressed", "false"); changed = true; } }
    if (changed) push();
  }
  function linkList(title, ids) {
    var wrap = h("div"); wrap.appendChild(h("h4", "", title + " (" + ids.length + ")"));
    var ul = h("ul");
    ids.slice(0, 40).forEach(function (id) { var m = S.byId[id]; if (!m) return; var li = h("li"), b = h("button", "", (m.stub ? "⚠ " : "") + m.title); b.type = "button"; b.addEventListener("click", function () { select(id, true); }); li.appendChild(b); ul.appendChild(li); });
    if (!ids.length) { var e = h("p", "muted", "none"); wrap.appendChild(e); } else wrap.appendChild(ul);
    return wrap;
  }
  function uniq(a) { return a.filter(function (x, i) { return a.indexOf(x) === i; }); }
  function card(n) {
    el.card.textContent = "";
    var x = h("button", "x", "×"); x.type = "button"; x.setAttribute("aria-label", "Close"); x.addEventListener("click", function () { select(null); }); el.card.appendChild(x);
    el.card.appendChild(h("h3", "", n.title));
    if (!n.stub && n.url) { var o = h("a", "open btn", "Open in Drive ↗"); o.href = n.url; o.target = "_blank"; o.rel = "noopener noreferrer"; el.card.appendChild(o); }
    var meta = h("div", "meta");
    if (n.stub) meta.appendChild(h("span", "bv-pill", "unresolved link"));
    else { var t = h("span", "bv-pill c", n.type); setVar(t, rgb(baseRGB(n))); meta.appendChild(t); if (n.domain) { var d = h("span", "bv-pill c", n.domain); setVar(d, rgb(pal(top(n.domain)))); meta.appendChild(d); }
      if (n.superseded) meta.appendChild(h("span", "bv-pill", "superseded")); if (n.modified) meta.appendChild(h("span", "bv-pill", "modified " + ago(n.modified) + " ago")); }
    meta.appendChild(h("span", "bv-pill", (n.deg || 0) + " link" + (n.deg === 1 ? "" : "s")));
    el.card.appendChild(meta);
    if (n.tags && n.tags.length) { var tg = h("div", "bv-tags"); n.tags.forEach(function (x) { tg.appendChild(h("span", "", "#" + x)); }); el.card.appendChild(tg); }
    if (n.stub) { el.card.appendChild(h("p", "muted", "No note with this name exists yet. These notes link to it:")); el.card.appendChild(linkList("Linked from", uniq(nbrs(n.id)))); }
    else {
      var a = S.adj[n.id] || { out: [], in: [] };
      el.card.appendChild(linkList("Links to", uniq(a.out))); el.card.appendChild(linkList("Linked from", uniq(a.in)));
    }
    el.card.hidden = false;
  }

  // ------------------------------------------------------------------ the right panel
  function bars(rows, total, colorFn) {
    var wrap = h("div");
    rows.forEach(function (kv) { var r = h("div", "bv-bar"); r.appendChild(h("span", "", kv[0])); r.appendChild(h("span", "muted", String(kv[1]))); var b = h("div", "b"), i = h("i"); i.style.width = Math.max(2, Math.round(100 * kv[1] / total)) + "%"; setVar(i, colorFn(kv[0])); b.appendChild(i); r.appendChild(b); wrap.appendChild(r); });
    return wrap;
  }
  function info() {
    var box = $("bv-info"); box.textContent = "";
    var notes = S.nodes.filter(function (n) { return !n.stub; }), stubs = S.nodes.length - notes.length;
    var st = h("div", "bv-stats");
    [["notes", notes.length], ["links", S.edges.length], ["unresolved", stubs]].forEach(function (kv) { var d = h("div"); d.appendChild(h("b", "", String(kv[1]))); d.appendChild(h("span", "", kv[0])); st.appendChild(d); });
    box.appendChild(st);
    if (!notes.length) return;
    box.appendChild(h("h4", "", "Domains")); box.appendChild(bars(counts(function (n) { return top(n.domain); }).slice(0, 12), notes.length, function (k) { return rgb(pal(k)); }));
    box.appendChild(h("h4", "", "Types")); box.appendChild(bars(counts(function (n) { return n.type || "note"; }).slice(0, 10), notes.length, function (k) { return S.colorBy === "type" ? rgb(pal(k)) : css("--accent"); }));
    var tags = {}; notes.forEach(function (n) { (n.tags || []).forEach(function (t) { tags[t] = (tags[t] || 0) + 1; }); });
    var tk = Object.keys(tags).sort(function (a, b) { return tags[b] - tags[a]; }).slice(0, 24);
    if (tk.length) { box.appendChild(h("h4", "", "Top tags")); var tw = h("div", "bv-tags"); tk.forEach(function (t) { tw.appendChild(h("span", "", "#" + t + " " + tags[t])); }); box.appendChild(tw); }
    box.appendChild(h("h4", "", "Most connected")); box.appendChild(noteList(notes.slice().sort(function (a, b) { return b.deg - a.deg; }).slice(0, 8), function (n) { return n.deg + " links"; }));
  }
  function noteList(ns, metaFn) {
    var ul = h("ul", "bv-list");
    ns.forEach(function (n) { var li = h("li"), b = h("button"); b.type = "button"; var i = h("i"); setVar(i, rgb(baseRGB(n))); b.appendChild(i); b.appendChild(h("span", "t", n.title)); b.appendChild(h("span", "m", metaFn(n))); b.addEventListener("click", function () { select(n.id, true); }); li.appendChild(b); ul.appendChild(li); });
    if (!ns.length) { var li2 = h("li"); li2.appendChild(h("span", "muted", "nothing here")); ul.appendChild(li2); }
    return ul;
  }
  function lists() {
    var rec = $("bv-recent"), un = $("bv-unres"); rec.textContent = ""; un.textContent = "";
    var recent = S.nodes.filter(function (n) { return !n.stub && n.modified; }).sort(function (a, b) { return a.modified < b.modified ? 1 : -1; }).slice(0, 40);
    recent.forEach(function (n) { var li = noteList([n], function (m) { return (ago(m.modified) || "?") + " ago · " + top(m.domain); }).firstChild; rec.appendChild(li); });
    if (!recent.length) rec.appendChild(h("li", "muted", "No notes yet."));
    var stubs = S.nodes.filter(function (n) { return n.stub; }).sort(function (a, b) { return (b.referrers || 0) - (a.referrers || 0); }).slice(0, 80);
    stubs.forEach(function (n) { var li = noteList([n], function (m) { return (m.referrers || 0) + " note" + (m.referrers === 1 ? "" : "s"); }).firstChild; un.appendChild(li); });
    if (!stubs.length) un.appendChild(h("li", "muted", "None: every wikilink points at a note."));
  }
  function panels() { info(); lists(); }
  function tab(name) {
    root.querySelectorAll(".bv-tabs [role=tab]").forEach(function (b) { b.setAttribute("aria-selected", b.getAttribute("data-tab") === name ? "true" : "false"); });
    root.querySelectorAll(".bv-pane").forEach(function (p) { p.hidden = p.getAttribute("data-pane") !== name; });
    if (el.body.classList.contains("collapsed")) setCollapsed(false);
    if (window.matchMedia("(max-width: 900px)").matches) el.panel.classList.add("open");
  }
  function setCollapsed(on) { el.body.classList.toggle("collapsed", on); $("bv-collapse").setAttribute("aria-label", on ? "Expand the panel" : "Collapse the panel"); setTimeout(resize, 60); }
  root.querySelectorAll(".bv-tabs [role=tab]").forEach(function (b) { b.addEventListener("click", function () {
    var same = b.getAttribute("aria-selected") === "true";
    if (same && window.matchMedia("(max-width: 900px)").matches) { el.panel.classList.toggle("open"); return; }
    tab(b.getAttribute("data-tab")); }); });
  $("bv-collapse").addEventListener("click", function () { setCollapsed(!el.body.classList.contains("collapsed")); });

  // ------------------------------------------------------------------ the overlay: labels, cluster names, live-update rings
  var ctx = el.labels.getContext("2d"), dpr = Math.min(window.devicePixelRatio || 1, 2), last = 0, centroidAt = 0;
  function resizeOverlay() { var d = size(); el.labels.width = d.w * dpr; el.labels.height = d.h * dpr; }
  function resize() { var d = size(); resizeOverlay(); if (S.view) S.view.width(d.w).height(d.h); }
  function project(n) {
    if (!S.view || n.x == null) return null;
    var p = S.mode === "3d" ? S.view.graph2ScreenCoords(n.x, n.y, n.z || 0) : S.view.graph2ScreenCoords(n.x, n.y);
    return p && isFinite(p.x) ? p : null;
  }
  function projectXYZ(x, y, z) { return project({ x: x, y: y, z: z }); }
  function computeCentroids() {
    var c = {}; S.nodes.forEach(function (n) { if (n.stub || n.x == null || !S.visIds || !S.visIds[n.id]) return; var k = top(n.domain), a = c[k] || (c[k] = { x: 0, y: 0, z: 0, n: 0 }); a.x += n.x; a.y += n.y; a.z += n.z || 0; a.n++; });
    S.centroids = Object.keys(c).filter(function (k) { return c[k].n >= 4; }).map(function (k) { return { k: k, x: c[k].x / c[k].n, y: c[k].y / c[k].n, z: c[k].z / c[k].n, n: c[k].n }; }).sort(function (a, b) { return b.n - a.n; }).slice(0, 12);
  }
  function overlap(rects, r) { for (var i = 0; i < rects.length; i++) { var q = rects[i]; if (r.x < q.x + q.w && r.x + r.w > q.x && r.y < q.y + q.h && r.y + r.h > q.y) return true; } return false; }
  function frame(now) {
    requestAnimationFrame(frame);
    if (document.hidden || !S.view || now - last < 32) return; last = now;
    var d = size(); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, d.w, d.h);
    var light = isLight(), fg = css("--fg"), halo = light ? "rgba(255,255,255,0.85)" : "rgba(11,13,18,0.8)", rects = [], i, p;
    if (now - centroidAt > 700) { centroidAt = now; computeCentroids(); }
    ctx.textBaseline = "middle"; ctx.textAlign = "center"; ctx.lineJoin = "round";
    if (!dimmed()) for (i = 0; i < S.centroids.length; i++) {   // cluster (domain) names
      var cc = S.centroids[i]; p = projectXYZ(cc.x, cc.y, cc.z); if (!p || p.x < 0 || p.y < 0 || p.x > d.w || p.y > d.h) continue;
      var txt = cc.k.toUpperCase(), w = txt.length * 11 + 14, r = { x: p.x - w / 2, y: p.y - 11, w: w, h: 22 };
      if (overlap(rects, r)) continue; rects.push(r);
      ctx.font = "700 14px -apple-system, Inter, system-ui, sans-serif"; ctx.lineWidth = 4; ctx.strokeStyle = halo; var sp = txt.split("").join("\u200a");
      ctx.strokeText(sp, p.x, p.y); ctx.globalAlpha = 0.95; ctx.fillStyle = rgb(pal(cc.k)); ctx.fillText(sp, p.x, p.y); ctx.globalAlpha = 1; ctx.lineWidth = 3;
    }
    var want = [], seen = {};
    function add(n) { if (n && !seen[n.id]) { seen[n.id] = 1; want.push(n); } }
    if (S.sel) { add(S.byId[S.sel]); nbrs(S.sel).slice(0, 14).forEach(function (id) { add(S.byId[id]); }); }
    if (S.hits) Object.keys(S.hits).slice(0, 12).forEach(function (id) { add(S.byId[id]); });
    if (!S.sel) S.labelNodes.forEach(add);
    ctx.font = "500 11.5px -apple-system, Inter, system-ui, sans-serif"; ctx.lineWidth = 3;
    for (i = 0; i < want.length; i++) {
      var n = want[i]; if (!S.visIds || !S.visIds[n.id]) continue; p = project(n); if (!p || p.x < -20 || p.y < -10 || p.x > d.w + 20 || p.y > d.h + 10) continue;
      var t = n.title.length > 34 ? n.title.slice(0, 33) + "…" : n.title, w2 = ctx.measureText(t).width + 6, r2 = { x: p.x - w2 / 2, y: p.y + 7, w: w2, h: 15 };
      if (n.id !== S.sel && overlap(rects, r2)) continue; rects.push(r2);
      ctx.strokeStyle = halo; ctx.strokeText(t, p.x, p.y + 14); ctx.fillStyle = fg; ctx.fillText(t, p.x, p.y + 14);
    }
    // glow rings for what the indexer just changed, and fading ghosts for what it removed
    var ids = Object.keys(S.glow);
    for (i = 0; i < ids.length; i++) {
      var g = S.glow[ids[i]], k = (now - g.t0) / 2600; if (k >= 1) { delete S.glow[ids[i]]; continue; }
      var gn = S.byId[ids[i]]; p = gn && project(gn); if (!p) continue;
      var e = reduced ? 0.35 : 1 - Math.pow(1 - k, 3); ctx.beginPath(); ctx.arc(p.x, p.y, 6 + 30 * e, 0, 6.2832); ctx.lineWidth = 2.2 * (1 - k) + 0.4; ctx.strokeStyle = rgb(g.c, 0.9 * (1 - k)); ctx.stroke();
      ctx.beginPath(); ctx.arc(p.x, p.y, 4 + 3 * (1 - k), 0, 6.2832); ctx.fillStyle = rgb(g.c, 0.85 * (1 - k)); ctx.fill();
    }
    S.ghosts = S.ghosts.filter(function (gh) { var k2 = (now - gh.t0) / 1400; if (k2 >= 1) return false; p = projectXYZ(gh.x, gh.y, gh.z); if (!p) return true;
      ctx.beginPath(); ctx.arc(p.x, p.y, 22 * (1 - k2) + 2, 0, 6.2832); ctx.lineWidth = 2; ctx.strokeStyle = rgb(gh.c, 0.8 * (1 - k2)); ctx.setLineDash([4, 3]); ctx.stroke(); ctx.setLineDash([]); return true; });
  }

  // ------------------------------------------------------------------ live updates
  function flash(ids, color) { var now = performance.now(); ids.forEach(function (id) { S.glow[id] = { t0: now, c: color }; }); }
  function applyDelta(d) {
    var now = performance.now();
    (d.nodes_removed || []).forEach(function (id) { var n = S.byId[id]; if (n && n.x != null) S.ghosts.push({ x: n.x, y: n.y, z: n.z || 0, t0: now, c: baseRGB(n) }); delete S.byId[id]; if (S.sel === id) { S.sel = null; el.card.hidden = true; } });
    S.nodes = S.nodes.filter(function (n) { return S.byId[n.id]; });
    var dead = {}; (d.edges_removed || []).forEach(function (e) { dead[edgeKey(e)] = 1; });
    S.edges = S.edges.filter(function (e) { return !dead[edgeKey(e)] && S.byId[e.s] && S.byId[e.t]; });
    var have = {}; S.edges.forEach(function (e) { have[edgeKey(e)] = 1; });
    var addIds = [], chgIds = [];
    (d.nodes_added || []).forEach(function (n) { if (S.byId[n.id]) return; var o = Object.assign({}, n); S.byId[n.id] = o; S.nodes.push(o); addIds.push(n.id); });
    (d.nodes_changed || []).forEach(function (n) { var o = S.byId[n.id]; if (o) { Object.assign(o, n); chgIds.push(n.id); } });
    (d.edges_added || []).forEach(function (e) { if (S.byId[e.s] && S.byId[e.t] && !have[edgeKey(e)]) { have[edgeKey(e)] = 1; S.edges.push(e); } });
    degrees();
    addIds.forEach(function (id) {   // a new node starts beside a neighbour, so it grows out of the graph instead of flying in from nowhere
      var n = S.byId[id], nb = nbrs(id).map(function (i) { return S.byId[i]; }).filter(function (m) { return m && m.x != null; })[0];
      if (nb) { n.x = nb.x + (Math.random() - 0.5) * 12; n.y = nb.y + (Math.random() - 0.5) * 12; if (S.mode === "3d") n.z = (nb.z || 0) + (Math.random() - 0.5) * 12; }
    });
    S.counts = d.counts || S.counts; S.truncated = d.truncated || S.truncated; S.updatedAt = new Date().toISOString();
    push(); panels(); if (S.sel && S.byId[S.sel]) card(S.byId[S.sel]);
    flash(addIds, hex2rgb(css("--ok"))); flash(chgIds, hex2rgb(css("--accent")));
    if (S.view && (addIds.length || (d.nodes_removed || []).length)) { try { S.view.d3ReheatSimulation(); } catch (e) { /* ignore */ } }
    document.dispatchEvent(new CustomEvent("bv:delta", { detail: { added: addIds.length, changed: chgIds.length, removed: (d.nodes_removed || []).length } }));
  }
  function stream() {
    if (!window.EventSource) return;
    var es = new EventSource(root.getAttribute("data-stream"));
    es.addEventListener("hello", function () { el.live.className = "live-dot on"; el.live.title = "live: updates arrive as the indexer changes the graph"; });
    es.addEventListener("delta", function (e) { try { applyDelta(JSON.parse(e.data)); } catch (x) { /* ignore a bad frame */ } });
    es.addEventListener("resync", function () { load(true); });
    es.onerror = function () { el.live.className = "live-dot err"; el.live.title = "reconnecting…"; };
  }

  // ------------------------------------------------------------------ loading
  function fail(text, retry) {
    el.msg.hidden = false; el.msg.textContent = "";
    var b = h("div"); b.appendChild(h("b", "", "Graph unavailable")); b.appendChild(h("p", "", text));
    if (retry) { var r = h("button", "primary", "Try again"); r.type = "button"; r.addEventListener("click", function () { load(false); }); b.appendChild(r); }
    el.msg.appendChild(b);
  }
  function load(resync) {
    if (!resync) { el.msg.hidden = false; el.msg.textContent = "Loading the graph…"; }
    return fetch(root.getAttribute("data-graph"), { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (v) {
        if (!v.ok || !v.graph) { fail((v.reason_text || "the Brain could not be read") + ".", true); return; }
        ingest(v.graph); S.updatedAt = new Date(Date.now() - (v.age_s || 0) * 1000).toISOString();
        if (!S.nodes.length) { el.msg.hidden = false; el.msg.textContent = "The Brain has no notes yet."; }
        else el.msg.hidden = true;
        if (!S.view) setMode(S.mode); else push();
        panels();
      })
      .catch(function () { fail("the console could not reach the hub.", true); });
  }

  // ------------------------------------------------------------------ toolbar, search, keys
  function press(id, fn) { var b = $(id); b.addEventListener("click", function () { var on = b.getAttribute("aria-pressed") !== "true"; b.setAttribute("aria-pressed", on); fn(on); }); }
  $("bv-3d").addEventListener("click", function () { setMode("3d"); }); $("bv-2d").addEventListener("click", function () { setMode("2d"); });
  root.querySelectorAll("[data-color]").forEach(function (b) { b.addEventListener("click", function () {
    S.colorBy = b.getAttribute("data-color"); store.set("color", S.colorBy);
    root.querySelectorAll("[data-color]").forEach(function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); }); legend(); refreshStyle(); info(); }); });
  root.querySelectorAll("[data-color]").forEach(function (x) { x.setAttribute("aria-pressed", x.getAttribute("data-color") === S.colorBy ? "true" : "false"); });
  press("bv-size", function (on) { S.sizeByLinks = on; refreshStyle(); });
  press("bv-orphans", function (on) { S.hideOrphans = on; push(); });
  press("bv-stubs", function (on) { S.showStubs = on; push(); });
  $("bv-fit").addEventListener("click", function () { fit(600); });
  $("bv-reset").addEventListener("click", function () { S.off = { domain: {}, type: {} }; S.hideOrphans = false; S.showStubs = true; S.hits = null; S.sel = null; el.card.hidden = true;
    $("bv-orphans").setAttribute("aria-pressed", "false"); $("bv-stubs").setAttribute("aria-pressed", "true"); push(); refreshStyle(); fit(600); });
  root.addEventListener("click", function (e) {
    var row = e.target.closest && e.target.closest(".bv-hit"); if (!row || e.target.closest("a")) return;
    var id = row.getAttribute("data-id"); if (id && S.byId[id]) { S.hits = {}; S.hits[id] = 1; select(id, true); var res = $("brain-results"); if (res) res.textContent = ""; }
  });
  document.body.addEventListener("htmx:afterSettle", function () {
    var rows = root.querySelectorAll("#brain-results .bv-hit"), hits = {}, first = null;
    rows.forEach(function (r) { var id = r.getAttribute("data-id"); if (id && S.byId[id]) { hits[id] = 1; if (!first) first = id; } });
    S.hits = first ? hits : null; refreshStyle();
    if (first) { var n = S.byId[first]; reveal(n); flyTo(n); }
  });
  document.addEventListener("keydown", function (e) {
    var t = e.target, typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
    if (e.key === "Escape") { S.hits = null; if (S.sel) select(null); else refreshStyle(); var res = $("brain-results"); if (res && !typing) res.textContent = ""; return; }
    if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "f") fit(600); else if (e.key === "3") setMode("3d"); else if (e.key === "2") setMode("2d");
  });
  // the Librarian chat: Enter sends, Shift+Enter is a new line; the feed is live through the dashboard stream
  document.addEventListener("keydown", function (e) {
    var t = e.target; if (!t || t.tagName !== "TEXTAREA" || t.closest("#lib-form") == null) return;
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); var f = $("lib-form"); if (f.requestSubmit) f.requestSubmit(); else f.dispatchEvent(new Event("submit", { cancelable: true })); }
  });
  document.addEventListener("submit", function (e) {
    var f = e.target; if (!f || f.id !== "lib-form") return; e.preventDefault();
    var ta = f.querySelector("textarea"), res = $("lib-result"), body = ta.value; if (!body.trim()) return;
    var data = new URLSearchParams(); data.set("body", body);
    fetch(f.action, { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded" }, body: data.toString() })
      .then(function (r) { return r.json(); }).then(function (v) { res.textContent = v.ok ? "" : v.text; res.className = v.ok ? "muted" : "err"; if (v.ok) { ta.value = ""; } })
      .catch(function () { res.textContent = "not sent: the hub did not answer"; res.className = "err"; });
  });
  function libFeed() {
    var feed = $("lib-feed"); if (!feed || feed.__live || !window.EventSource) return; feed.__live = true;
    feed.scrollTop = feed.scrollHeight;
    var room = feed.getAttribute("data-room"), es = new EventSource("/dashboard/stream");
    es.addEventListener("message", function (e) {
      var m; try { m = JSON.parse(e.data); } catch (x) { return; } if (m.room_id !== room) return;
      var empty = feed.querySelector(".empty"); if (empty) empty.remove();
      var li = h("li", m.from === "ayman" ? "me" : (m.kind === "system" || m.kind === "status" ? "sys" : "")), meta = h("div", "meta", m.from + " · #" + m.seq); meta.title = m.sent_at; li.appendChild(meta); li.appendChild(h("div", "", m.content)); feed.appendChild(li);
      while (feed.children.length > 80) feed.removeChild(feed.firstChild); feed.scrollTop = feed.scrollHeight;
    });
  }
  document.body.addEventListener("htmx:afterSettle", libFeed);
  document.body.addEventListener("htmx:afterSwap", function (e) { var d = $("lib-status"); var dot = $("bv-lib-dot"); if (d && dot && e.target === d) { var s = d.querySelector(".dot"); if (s) dot.className = s.className; } });

  // theme changes recolor everything
  new MutationObserver(function () { palCache = {}; refreshStyle(); legend(); chips(); info(); }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  if (window.ResizeObserver) new ResizeObserver(function () { resize(); }).observe(el.stage); else window.addEventListener("resize", resize);
  window.__bv = { state: S, select: select, fit: fit, setMode: setMode, applyDelta: applyDelta };  // for the QA scripts
  resizeOverlay(); requestAnimationFrame(frame); setInterval(status, 5000);
  $("bv-3d").setAttribute("aria-pressed", S.mode === "3d"); $("bv-2d").setAttribute("aria-pressed", S.mode === "2d");
  load(false).then(function () { stream(); libFeed(); });
})();
