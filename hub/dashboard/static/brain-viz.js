/* TASK-131/134: the Brain tab's live knowledge graph, laid out like a brain: domain hubs -> subdomain hubs -> notes (docs/brain-structure.md).
   Vanilla JS, no build step; 3d-force-graph and force-graph are vendored in ./vendor (see VENDOR.md). The hub builds the hierarchy
   (hub/console/brain_tree.py: real hub notes, virtual hubs for folders without one, structural edges, counts); this file draws it,
   lays it out (hierarchical link distances, mass-scaled charge, collisions, spacing that grows with the clusters), collapses and
   expands hubs, and applies live deltas. Everything shown is a POINTER (title, type, domain, tags, modified time, Drive link): note text
   never reaches this page. All text is rendered with textContent (or escaped for the library's tooltip); no inline styles (CSP). */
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
    set: function (k, v) { try { localStorage.setItem("bv." + k, v); } catch (e) { /* private mode */ } },
    del: function (k) { try { localStorage.removeItem("bv." + k); } catch (e) { /* private mode */ } } };
  var OPEN_ALL_UNDER = 220;   // up to this many notes every hub starts expanded; bigger brains start as clusters (hubs only)
  var POS_KEY = "pos2", POS_MAX = 4000;

  var S = {
    mode: store.get("mode") || (phone ? "2d" : "3d"), colorBy: store.get("color") || "domain", sizeByLinks: true, hideOrphans: false, showStubs: true,
    showStruct: store.get("struct") !== "0", off: { domain: {}, type: {} }, nodes: [], byId: {}, edges: [], adj: {}, kids: {}, open: {}, links: [],
    sel: null, hits: null, glow: {}, ghosts: [], view: null, truncated: null, counts: null, updatedAt: null, fitted: false, labelNodes: [],
    rotateTimer: null, pos: {}, posTimer: null, rot: { a: 0, tx: 0, ty: 0 }, dist0: 0, settled: false, visIds: {}, lastClick: null, clickTimer: null, seeded: false,
  };
  if (S.mode !== "2d" && S.mode !== "3d") S.mode = "3d";
  if (S.colorBy !== "type") S.colorBy = "domain";
  try { S.pos = JSON.parse(store.get(POS_KEY) || "{}") || {}; } catch (e) { S.pos = {}; }

  // ------------------------------------------------------------------ small helpers
  function h(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function esc(s) { return String(s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function css(n) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); }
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
  function rgb(a, alpha) { return alpha == null || alpha >= 1 ? "rgb(" + a[0] + "," + a[1] + "," + a[2] + ")" : "rgba(" + a[0] + "," + a[1] + "," + a[2] + "," + alpha + ")"; }
  function hex2rgb(c) { c = (c || "").trim(); if (c[0] === "#" && c.length === 7) { var v = parseInt(c.slice(1), 16); return [(v >> 16) & 255, (v >> 8) & 255, v & 255]; } return [200, 160, 60]; }
  function dkOf(n) { return n.dk || "unfiled"; }
  function keyOf(n) { return S.colorBy === "type" && !n.hub ? n.type || "note" : dkOf(n); }
  function baseRGB(n) { return n.stub ? hex2rgb(css("--warn")) : n.hub === "root" ? (isLight() ? [60, 68, 100] : [205, 210, 232]) : pal(keyOf(n)); }   // the root is neutral: it belongs to no domain
  function setVar(node, v) { node.style.setProperty("--c", v); }
  function isNote(n) { return !n.stub && !n.virtual; }
  function isHub(n) { return !!n.hub; }
  function hubLabel(n) { return n.hub ? String(n.title).replace(/ - Index$/, "") : n.title; }   // "Business - Index" reads as "Business"
  function isConcept(n) { return !n.hub && n.is_hub && n.hub_level === "concept"; }

  // ------------------------------------------------------------------ data: nodes, structure, expansion state
  function realDegrees() {
    S.nodes.forEach(function (n) { n.deg = 0; }); S.adj = {}; S.kids = {};
    S.edges.forEach(function (e) {
      if (e.struct) return;
      var a = S.byId[e.s], b = S.byId[e.t]; if (!a || !b) return;
      a.deg++; b.deg++;
      (S.adj[e.s] = S.adj[e.s] || { out: [], in: [] }).out.push(e.t);
      (S.adj[e.t] = S.adj[e.t] || { out: [], in: [] }).in.push(e.s);
    });
    S.nodes.forEach(function (n) { if (n.home && S.byId[n.home]) (S.kids[n.home] = S.kids[n.home] || []).push(n.id); });
  }
  function brainScale() { return Math.min(1, Math.sqrt(noteCount()) / 25); }   // ~0 for a tiny brain, 1 from about 600 notes: how far apart the domains may push
  function noteCount() { var c = 0; S.nodes.forEach(function (n) { if (isNote(n) && !n.hub) c++; }); return c; }
  function defaultOpen(n) { return noteCount() <= OPEN_ALL_UNDER ? true : n.hub === "domain" || n.hub === "root"; }
  function syncOpen() { S.nodes.forEach(function (n) { if (n.hub && S.open[n.id] == null) S.open[n.id] = defaultOpen(n); }); }
  function isOpen(n) { return !!S.open[n.id]; }
  function ingest(g) {
    var old = S.byId, byId = {}, nodes = [];
    g.nodes.forEach(function (n) { var o = old[n.id]; var node = o ? Object.assign(o, n) : Object.assign({}, n); byId[n.id] = node; nodes.push(node); });
    S.byId = byId; S.nodes = nodes; S.edges = g.edges.slice(); S.truncated = g.truncated; S.counts = g.counts;
    realDegrees(); syncOpen(); primeColors(); seedAll();
  }
  function ancestors(n) { var out = [], cur = n, guard = 0; while (cur && cur.home && guard++ < 6) { cur = S.byId[cur.home]; if (cur) out.push(cur); } return out; }
  function visible(n) {
    if (n.stub) {
      if (!S.showStubs) return false;
      var a = S.adj[n.id]; return !!a && a.in.some(function (i) { var m = S.byId[i]; return m && visible(m); });
    }
    if (S.off.domain[dkOf(n)]) return false;
    var anc = ancestors(n);
    for (var i = 0; i < anc.length; i++) if (!isOpen(anc[i])) return false;   // a collapsed hub hides everything under it
    if (n.hub) return true;
    if (S.off.type[n.type || "note"]) return false;
    if (S.hideOrphans && n.deg === 0) return false;
    return true;
  }
  function rep(id) { var n = S.byId[id]; var guard = 0; while (n && !S.visIds[n.id] && guard++ < 6) n = n.home ? S.byId[n.home] : null; return n && S.visIds[n.id] ? n : null; }
  function graphData() {
    var vis = {}, nodes = [];
    S.nodes.forEach(function (n) { if (!n.stub && visible(n)) { vis[n.id] = 1; nodes.push(n); } });
    S.visIds = vis;
    S.nodes.forEach(function (n) { if (n.stub && visible(n)) { vis[n.id] = 1; nodes.push(n); } });
    var links = [], agg = {};
    if (S.showStruct) S.edges.forEach(function (e) { if (e.struct && vis[e.s] && vis[e.t]) links.push({ source: e.s, target: e.t, kind: "struct", rel: "STRUCT", w: 1 }); });
    S.edges.forEach(function (e) {
      if (e.struct) return;
      var a = vis[e.s] ? S.byId[e.s] : rep(e.s), b = vis[e.t] ? S.byId[e.t] : rep(e.t);
      if (!a || !b || a === b) return;
      var key = a.id < b.id ? a.id + "\u0001" + b.id : b.id + "\u0001" + a.id, cross = dkOf(a) !== dkOf(b) && a.dk && b.dk;
      var l = agg[key];
      if (l) { l.w++; return; }
      l = agg[key] = { source: a.id, target: b.id, kind: cross ? "cross" : (e.rel === "PART_OF" ? "part" : "real"), rel: e.rel, w: 1, folded: !(a.id === e.s && b.id === e.t) && !(a.id === e.t && b.id === e.s) };
      links.push(l);
    });
    S.links = links;
    return { nodes: nodes, links: links };
  }
  function nbrIds(id) {
    var a = S.adj[id], out = a ? a.out.concat(a.in) : [], n = S.byId[id];
    if (n && n.home) out.push(n.home);
    if (n && n.hub && S.kids[id]) out = out.concat(S.kids[id]);
    return out;
  }
  function mass(n) {
    if (n.hub === "root") return 20;
    if (n.hub === "domain") return 12 + Math.sqrt(n.count || 0) * 2.2;
    if (n.hub === "subdomain") return 5 + Math.sqrt(n.count || 0) * 1.3;
    if (n.stub) return 0.4;
    return 1 + Math.sqrt(n.deg || 0) * 0.25 + (isConcept(n) ? 1.5 : 0);
  }

  // ------------------------------------------------------------------ colors / sizes (functions given to the library)
  function dimmed() { return S.sel || (S.hits && Object.keys(S.hits).length); }
  function inFocus(n) {
    if (S.sel) { if (n.id === S.sel) return true; return nbrIds(S.sel).indexOf(n.id) >= 0; }
    if (S.hits && Object.keys(S.hits).length) return !!S.hits[n.id];
    return true;
  }
  function nodeColor(n) {
    var c = baseRGB(n), a = 1;
    if (n.virtual) a = 0.78;
    if (n.sys && !n.stub) a *= 0.4;   // the system domains (Agents, System) and their notes are dimmed by default
    if (dimmed() && !inFocus(n)) a = Math.min(a, 0.16);
    return rgb(c, a);
  }
  function nodeVal(n) {
    var d;
    if (n.hub === "root") d = 16 + Math.sqrt(n.count || 0) * 2;
    else if (n.hub === "domain") d = 10 + Math.sqrt(n.count || 0) * 2.4;
    else if (n.hub === "subdomain") d = 4 + Math.sqrt(n.count || 0) * 1.3;
    else if (n.stub) d = 1.1;
    else if (isConcept(n)) d = 3 + Math.sqrt(n.deg || 0) * 0.9;
    else d = S.sizeByLinks ? 1 + Math.sqrt(n.deg || 0) * 1.2 : 1.8;
    if (S.hits && S.hits[n.id]) d += 2.5; if (S.sel === n.id) d += 2;
    return d;
  }
  function worldRadius(n) { return S.mode === "3d" ? Math.cbrt(nodeVal(n)) * 4 : Math.sqrt(nodeVal(n)) * 1.8; }
  function endId(x) { return typeof x === "object" ? x.id : x; }
  function linkColor(l) {
    var s = endId(l.source), t = endId(l.target), light = isLight(), focus = S.sel && (s === S.sel || t === S.sel);
    if (focus) return rgb(hex2rgb(css("--accent")), 0.95);
    if (dimmed()) return light ? "rgba(20,25,40,0.05)" : "rgba(255,255,255,0.04)";
    if (l.kind === "struct") return light ? "rgba(20,25,40,0.22)" : "rgba(190,200,230,0.2)";   // "belongs to": visible, quieter than a real link
    if (l.kind === "cross") {   // a real link between domains: tinted with both domain colours
      var a = S.byId[s], b = S.byId[t], ca = a ? pal(dkOf(a)) : [160, 160, 160], cb = b ? pal(dkOf(b)) : [160, 160, 160];
      return rgb([(ca[0] + cb[0]) >> 1, (ca[1] + cb[1]) >> 1, (ca[2] + cb[2]) >> 1], light ? 0.5 : 0.55);
    }
    if (l.kind === "part") return rgb(hex2rgb(css("--accent")), light ? 0.45 : 0.5);
    return light ? "rgba(20,25,40,0.22)" : "rgba(190,200,230,0.22)";
  }
  function linkWidth(l) {
    var s = endId(l.source), t = endId(l.target);
    if (S.sel && (s === S.sel || t === S.sel)) return 1.6;
    if (l.kind === "struct") return 0.5;
    if (l.kind === "cross") return Math.min(1.4, 0.35 + Math.log2(1 + (l.w || 1)) * 0.25);
    return l.kind === "part" ? 0.9 : Math.min(1.5, 0.35 + Math.log2(1 + (l.w || 1)) * 0.2);
  }
  function tip(n) {
    var meta;
    if (n.hub) meta = (n.hub === "root" ? "root" : n.hub === "domain" ? "domain" : "subdomain") + " hub" + (n.virtual ? " (virtual: the folder)" : "") + " · " + (n.count || 0) + " note" + (n.count === 1 ? "" : "s");
    else if (n.stub) meta = "unresolved link · " + (n.referrers || 0) + " note" + (n.referrers === 1 ? "" : "s");
    else meta = esc(n.type) + (n.domain ? " · " + esc(n.domain) : "");
    return '<div class="bv-tip"><b>' + esc(hubLabel(n)) + "</b><small>" + meta + (n.deg ? " · " + n.deg + " link" + (n.deg === 1 ? "" : "s") : "") + "</small></div>";
  }

  // ------------------------------------------------------------------ seeding and saved positions
  function ringCenter(i, count, R) {
    if (S.mode === "3d" && count > 2) { var y = 1 - 2 * (i + 0.5) / count, r = Math.sqrt(Math.max(0, 1 - y * y)), phi = i * 2.399963; return { x: R * r * Math.cos(phi), y: R * y, z: R * r * Math.sin(phi) }; }
    var a = (2 * Math.PI * i) / Math.max(1, count); return { x: R * Math.cos(a), y: R * Math.sin(a), z: 0 };
  }
  function jitter(n, base, spread) {
    n.x = base.x + (Math.random() - 0.5) * spread; n.y = base.y + (Math.random() - 0.5) * spread; n.z = S.mode === "3d" ? (base.z || 0) + (Math.random() - 0.5) * spread : 0;
  }
  function savedAt(id) {   // a saved position, turned like the nodes already on screen
    var p = S.pos[id]; if (!p || !Core) return p;
    var q = Core.applyRigid(S.rot, p[0], p[1]); return [q.x, q.y, p[2]];
  }
  function seedAll() {   // positions before the first layout: domain hubs on a small ring/sphere (sized by the brain), the rest beside their hub
    S.nodes.forEach(function (n) { if (n.hub === "root" && n.x == null) { var p = savedAt(n.id); n.x = p ? p[0] : 0; n.y = p ? p[1] : 0; n.z = p ? p[2] : 0; } });   // the root is the centre of the brain
    var doms = S.nodes.filter(function (n) { return n.hub === "domain"; }).sort(function (a, b) { return a.id < b.id ? -1 : 1; });
    var R = (S.mode === "3d" ? 8 : 6) * Math.sqrt(Math.max(1, noteCount())) + 30, saved = 0, total = 0;
    doms.forEach(function (n, i) { if (n.x == null) { var p = savedAt(n.id); if (p) { n.x = p[0]; n.y = p[1]; n.z = p[2]; } else { var c = ringCenter(i, doms.length, R); n.x = c.x; n.y = c.y; n.z = c.z; } } });
    var order = S.nodes.filter(function (n) { return n.hub !== "domain"; }).sort(function (a, b) { return (b.hub ? 1 : 0) - (a.hub ? 1 : 0); });   // subdomain hubs before notes
    order.forEach(function (n) {
      total++;
      if (n.x != null) { saved++; return; }
      var p = savedAt(n.id);
      if (p) { n.x = p[0]; n.y = p[1]; n.z = p[2]; saved++; return; }
      var home = n.home ? S.byId[n.home] : null, nb = home && home.x != null ? home : null;
      if (!nb) { var a = S.adj[n.id], ids = a ? a.out.concat(a.in) : []; for (var i = 0; i < ids.length && !nb; i++) { var m = S.byId[ids[i]]; if (m && m.x != null) nb = m; } }
      if (nb) jitter(n, nb, n.hub ? 48 : 14); else jitter(n, { x: 0, y: 0, z: 0 }, R);
    });
    S.settled = total > 0 && saved / total >= 0.85;   // a layout we already know: it only needs to relax, not to unfold again
  }
  function savePositions() {
    clearTimeout(S.posTimer);
    S.posTimer = setTimeout(function () {
      var o = S.pos, c = 0;
      S.nodes.forEach(function (n) { if (n.x != null && isFinite(n.x)) { var q = Core ? Core.unRigid(S.rot, n.x, n.y) : n; o[n.id] = [Math.round(q.x * 10) / 10, Math.round(q.y * 10) / 10, Math.round((n.z || 0) * 10) / 10]; c++; } });
      var keys = Object.keys(o); if (keys.length > POS_MAX) keys.slice(0, keys.length - POS_MAX).forEach(function (k) { delete o[k]; });
      store.set(POS_KEY, JSON.stringify(o));
    }, 900);
  }

  // ------------------------------------------------------------------ the two viewers
  function collideForce() {
    var nodes = [];
    function f() {
      var grid = {}, i, n, k, three = S.mode === "3d", maxR = 0;
      for (i = 0; i < nodes.length; i++) { n = nodes[i]; n.__r = worldRadius(n) + 1.5 + (n.hub === "domain" ? Math.sqrt(n.count || 0) * 2.6 : n.hub === "subdomain" ? Math.sqrt(n.count || 0) * 1.4 : 0); if (n.__r > maxR) maxR = n.__r; }   // a hub keeps its whole cluster clear of the others
      var cell = Math.max(40, maxR * 2);
      for (i = 0; i < nodes.length; i++) { n = nodes[i]; if (n.x == null) continue;
        k = Math.floor(n.x / cell) + "," + Math.floor(n.y / cell) + (three ? "," + Math.floor((n.z || 0) / cell) : ""); (grid[k] = grid[k] || []).push(i); }
      for (i = 0; i < nodes.length; i++) {
        n = nodes[i]; if (n.x == null) continue;
        var cx = Math.floor(n.x / cell), cy = Math.floor(n.y / cell), cz = three ? Math.floor((n.z || 0) / cell) : 0;
        for (var dx = -1; dx <= 1; dx++) for (var dy = -1; dy <= 1; dy++) for (var dz = three ? -1 : 0; dz <= (three ? 1 : 0); dz++) {
          var bucket = grid[(cx + dx) + "," + (cy + dy) + (three ? "," + (cz + dz) : "")]; if (!bucket) continue;
          for (var b = 0; b < bucket.length; b++) {
            var j = bucket[b]; if (j <= i) continue; var m = nodes[j];
            var ddx = n.x - m.x, ddy = n.y - m.y, ddz = three ? (n.z || 0) - (m.z || 0) : 0, d2 = ddx * ddx + ddy * ddy + ddz * ddz, r = n.__r + m.__r;
            if (d2 >= r * r) continue;
            var d = Math.sqrt(d2) || 0.01, push = ((r - d) / d) * 0.35;
            n.vx += ddx * push; n.vy += ddy * push; if (three) n.vz += ddz * push; m.vx -= ddx * push; m.vy -= ddy * push; if (three) m.vz -= ddz * push;
          }
        }
      }
    }
    f.initialize = function (ns) { nodes = ns; };
    return f;
  }
  function domainPull(strength) {   // a weak pull of the domain hubs to the middle: a small brain stays compact, a big one spreads as its clusters grow
    var nodes = [];
    function f(alpha) { var three = S.mode === "3d"; for (var i = 0; i < nodes.length; i++) { var n = nodes[i]; if ((n.hub !== "domain" && n.hub !== "root") || n.x == null) continue; var k = strength * alpha * (n.hub === "root" ? 4 : 1); n.vx -= n.x * k; n.vy -= n.y * k; if (three) n.vz -= (n.z || 0) * k; } }
    f.initialize = function (ns) { nodes = ns; };
    return f;
  }
  function domainCohesion(strength) {   // a weak pull of every node toward the CURRENT position of its domain hub: domains read as regions
    var nodes = [];
    function f(alpha) {
      var hubs = {}, i, n, three = S.mode === "3d";
      for (i = 0; i < nodes.length; i++) { n = nodes[i]; if (n.hub === "domain" && n.x != null) hubs[dkOf(n)] = n; }
      for (i = 0; i < nodes.length; i++) {
        n = nodes[i]; if (n.x == null || n.hub === "domain" || n.hub === "root" || n.stub) continue;
        var h = hubs[dkOf(n)]; if (!h) continue;
        var k = strength * (n.hub === "subdomain" ? 2.5 : 1) * alpha;
        n.vx += (h.x - n.x) * k; n.vy += (h.y - n.y) * k; if (three) n.vz += ((h.z || 0) - (n.z || 0)) * k;
      }
    }
    f.initialize = function (ns) { nodes = ns; };
    return f;
  }
  function linkDist(l) {
    var s = typeof l.source === "object" ? l.source : S.byId[l.source], t = typeof l.target === "object" ? l.target : S.byId[l.target];
    if (l.kind === "struct") {
      var hub = t.hub ? t : s, other = hub === t ? s : t;
      if (s.hub && t.hub) {   // hub -> hub: domain -> root (medium-long), subdomain -> domain (medium, tight so a domain reads as one region)
        var big = s.hub === "root" || (s.hub === "domain" && t.hub !== "root") ? s : t, small = big === s ? t : s;
        return big.hub === "root" ? 64 + Math.sqrt(small.count || 0) * 2.4 : 34 + Math.sqrt(small.count || 0) * 2;
      }
      // note -> its hub: short, growing with the hub's size; better connected notes sit nearer, and a stable per-note spread
      // makes the cluster a disc around its hub instead of a perfect ring
      var spread = 0.75 + (hash(other.id) % 1000) / 1000 * 0.9, pull = 1.25 - Math.min(other.deg || 0, 6) / 6 * 0.5;
      return (12 + Math.sqrt(hub.count || 0) * (hub.hub === "domain" ? 1.1 : 0.9)) * spread * pull;
    }
    if (s.stub || t.stub) return 26;   // an unresolved link hangs close to the notes that point at it
    if (l.kind === "cross") return 50 + Math.min(100, Math.sqrt(noteCount()) * 3.5) + Math.min(60, (s.count || 0) * 0.15 + (t.count || 0) * 0.15);
    if (l.kind === "part") return 34;
    return 40;
  }
  function linkStr(l) {
    if (l.kind === "struct") { var s = typeof l.source === "object" ? l.source : S.byId[l.source], t = typeof l.target === "object" ? l.target : S.byId[l.target]; return s.hub && t.hub ? (s.hub === "root" || t.hub === "root" ? 0.55 : 0.95) : 0.7; }   // subdomain -> domain is strong: regions stay together
    var a = typeof l.source === "object" ? l.source : S.byId[l.source], b = typeof l.target === "object" ? l.target : S.byId[l.target];
    if (a.stub || b.stub) return 0.35;
    if (l.kind === "cross") return Math.min(0.15, 0.05 + (l.w || 1) * 0.012);   // weak: it shows the relation without collapsing the clusters
    if (l.kind === "part") return 0.25;
    return 0.1;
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
        .backgroundColor("rgba(0,0,0,0)").showNavInfo(false).nodeResolution(10).nodeOpacity(1).linkOpacity(1).linkDirectionalParticles(0);
    } else {
      if (!window.ForceGraph) throw new Error("2D library missing");
      g = new window.ForceGraph(el.canvas).backgroundColor("rgba(0,0,0,0)").nodeRelSize(1.8).linkDirectionalParticles(0)
        .enablePanInteraction(false);   // left drag pans the view and right drag turns it (below); the wheel still zooms
    }
    g.warmupTicks(S.settled ? 0 : 40).cooldownTicks(S.settled ? 50 : 260).d3VelocityDecay(S.settled ? 0.55 : 0.3);
    g.width(d.w).height(d.h).nodeId("id").nodeLabel(tip).nodeColor(nodeColor).nodeVal(nodeVal).linkColor(linkColor).linkWidth(linkWidth)
      .onNodeClick(onNode)
      .onBackgroundClick(function () { if (S.space || S.panMoved) return; select(null); })
      .onEngineStop(function () { savePositions(); if (!S.fitted && !S.userMoved) { S.fitted = true; fit(700); } });
    try {
      var three = mode === "3d", base = three ? 15 : 11;
      g.d3Force("link").distance(linkDist).strength(linkStr);
      g.d3Force("charge").strength(function (n) { var sc = brainScale(); return -base * mass(n) * (n.hub === "domain" ? 1 + 1.4 * sc : n.hub === "subdomain" ? 1 + 0.6 * sc : 1) - 2; }).distanceMax(three ? 380 : 340);   // hubs and big clusters repel more
    } catch (e) { /* library defaults */ }
    g.d3Force("collide", collideForce());
    g.d3Force("cohesion", domainCohesion(0.06));
    g.d3Force("domainpull", domainPull(0.05 + 0.1 * (1 - brainScale())));   // a small brain is held compact; a big one spreads as its clusters grow
    S.view = g;
    hookRender(g, mode);
    S.space = false; el.stage.classList.remove("panning", "grabbing");
    controls2d(mode === "2d");
    if (mode === "3d") { setupRotate(); tuneCamera(g); S.needSolid = 8; }
    return g;
  }
  function tuneCamera(g) {   // TASK-137: the library's default near 0.1 / far 125000 leaves almost no depth precision: nodes flickered and cut out
    try {
      var cam = g.camera(); cam.near = 2; cam.far = 12000; cam.updateProjectionMatrix();
      var c = g.controls && g.controls(); if (c && "minDistance" in c) { c.minDistance = 14; c.maxDistance = 9000; c.screenSpacePanning = true; c.panSpeed = 1; }   // every pan (Space+drag, right-drag, two fingers) moves in the screen plane
    } catch (e) { /* defaults */ }
  }
  function keepDepthRange(g) {   // the library re-applies its own near/far (0.1 / 125000); keep ours so depth precision holds
    var cam = g.camera(); if (cam.near !== 2 || cam.far !== 12000) { cam.near = 2; cam.far = 12000; cam.updateProjectionMatrix(); }
  }
  function solidify() {   // opaque nodes must be drawn as opaque (depth-written), not as transparent: transparent meshes are sorted per frame and pop
    if (!S.view || S.mode !== "3d") return;
    try { S.view.scene().traverse(function (o) { var m = o.__graphObjType === "node" && o.material; if (m && m.transparent && m.opacity >= 0.999) { m.transparent = false; m.depthWrite = true; m.needsUpdate = true; } }); } catch (e) { /* ignore */ }
  }
  // while the user orbits, zooms or pans the layout is frozen: a simulation still running (a delta, the cooldown) moves nodes under the cursor
  function interactStart() { S.interacting = true; clearTimeout(S.interTimer); if (S.view) { try { S.view.cooldownTicks(0); } catch (e) { /* ignore */ } } }
  function interactEnd() {
    clearTimeout(S.interTimer);
    S.interTimer = setTimeout(function () {
      S.interacting = false;
      if (S.view) { try { S.view.cooldownTicks(S.settled ? 50 : 260); if (S.pendingReheat) { S.pendingReheat = false; S.view.d3ReheatSimulation(); } } catch (e) { /* ignore */ } }
    }, 1200);
  }
  function setupRotate() {
    var c = S.view && S.view.controls && S.view.controls();
    if (!c || reduced) return; // prefers-reduced-motion: no auto-rotate
    c.autoRotate = true; c.autoRotateSpeed = 0.35;
    c.addEventListener("start", stopRotate);
  }
  function stopRotate() {   // the user took the camera (orbit, or Space+drag pan): no auto-rotate for a while
    var c = S.view && S.view.controls && S.view.controls(); if (!c) return;
    c.autoRotate = false; clearTimeout(S.rotateTimer);
    if (!reduced) S.rotateTimer = setTimeout(function () { if (S.mode === "3d" && !S.sel && !S.interacting) c.autoRotate = true; }, 25000);
  }
  function push() {
    if (!S.view) return;
    var data = graphData();
    S.view.graphData(data); S.needSolid = 8;
    S.labelNodes = data.nodes.filter(function (n) { return isNote(n) && !n.hub; }).sort(function (a, b) { return (b.deg || 0) - (a.deg || 0); }).slice(0, phone ? 6 : 12);
    chips(); legend(); status(); syncButtons();
  }
  function refreshStyle() { if (!S.view) return; S.needSolid = 8; S.view.nodeColor(nodeColor).nodeVal(nodeVal).linkColor(linkColor).linkWidth(linkWidth); }
  // TASK-138: "reset focus": animate the camera back to the brain's centre (the root hub, else the bounding-box centre) and fit everything in
  // view; 3D also returns to the default orbit angle. It never touches the layout positions, the filters or the selection.
  function focusPoints() { return S.nodes.filter(function (n) { return S.visIds[n.id] && n.x != null && (n.hub || (n.deg > 0 && !n.stub)); }); }
  function resetFocus(ms) {
    if (!S.view) return; ms = ms == null ? 900 : ms;
    var pts = focusPoints(), b = Core && Core.bounds(pts);
    if (!b) { try { S.view.zoomToFit(ms, phone ? 24 : 36); } catch (e) { /* not ready */ } return; }
    var root = S.nodes.filter(function (n) { return n.hub === "root" && S.visIds[n.id] && n.x != null; })[0];
    if (root) b = { cx: root.x, cy: root.y, cz: root.z || 0, radius: Core.radiusAround(pts, root.x, root.y, root.z || 0) };
    try {
      if (S.mode === "3d") {
        var cam = S.view.camera(), dist = Core.fitDistance(b.radius, cam.fov, cam.aspect, 1.15), dir = Core.defaultDirection();
        S.view.cameraPosition({ x: b.cx + dir.x * dist, y: b.cy + dir.y * dist, z: b.cz + dir.z * dist }, { x: b.cx, y: b.cy, z: b.cz }, ms);
      } else {
        var d = size(); S.view.centerAt(b.cx, b.cy, ms); S.view.zoom(Core.fitScale2d(b.radius, d.w, d.h, phone ? 24 : 40), ms);
      }
    } catch (e) { /* not ready */ }
    setTimeout(measure, ms + 150);
  }
  function fit(ms) { resetFocus(ms == null ? 600 : ms); }
  function measure() {   // the framing right after "fit" is zoom level 1
    if (!S.view) return;
    if (S.mode === "3d" && S.view.camera) { var p = S.view.camera().position; S.dist0 = Math.hypot(p.x, p.y, p.z) || S.dist0; } else if (S.mode === "2d") S.z0 = S.view.zoom();
  }
  function zoomLevel() {   // 1 = the framing after "fit"; grows as the camera comes in
    if (!S.view) return 1;
    if (S.mode === "2d") return Math.max(0.05, S.view.zoom() / (S.z0 || 1));
    var p = S.view.camera().position, d = Math.hypot(p.x, p.y, p.z); return S.dist0 && d ? S.dist0 / d : 1;
  }
  function flyTo(n, closer) {
    if (!S.view || n.x == null) return;
    if (S.mode === "3d") {
      var dist = closer ? 120 : 230, m = Math.hypot(n.x, n.y, n.z || 0) || 1, r = 1 + dist / m;
      S.view.cameraPosition(m < 1 ? { x: 0, y: 0, z: dist } : { x: n.x * r, y: n.y * r, z: (n.z || 0) * r }, n, 900);
      var c = S.view.controls && S.view.controls(); if (c) c.autoRotate = false;
    } else { S.view.centerAt(n.x, n.y, 600); S.view.zoom(Math.max(S.view.zoom(), closer ? 4 : 2.4), 600); }
  }
  function setMode(mode) {
    if (mode === S.mode && S.view) return;
    S.mode = mode; store.set("mode", mode); S.fitted = false;
    $("bv-3d").setAttribute("aria-pressed", mode === "3d"); $("bv-2d").setAttribute("aria-pressed", mode === "2d");
    try { makeView(mode); } catch (e) { S.mode = mode === "3d" ? "2d" : "3d"; fail("The " + mode.toUpperCase() + " view is not available here (WebGL?). Showing " + S.mode.toUpperCase() + "."); makeView(S.mode); $("bv-3d").setAttribute("aria-pressed", S.mode === "3d"); $("bv-2d").setAttribute("aria-pressed", S.mode === "2d"); }
    push(); S.userMoved = false;
    [1800, 4200, 8000].forEach(function (ms) { setTimeout(function () { if (!S.userMoved && S.view) fit(500); }, ms); });   // frame the brain as it settles, until the user takes the camera
  }

  // ------------------------------------------------------------------ expand / collapse (levels of detail)
  function hasKids(n) { return !!(n.hub && S.kids[n.id] && S.kids[n.id].length); }
  function setOpen(n, on) { S.open[n.id] = !!on; }
  function toggle(n) { if (!hasKids(n)) return; setOpen(n, !isOpen(n)); push(); refreshStyle(); if (S.sel === n.id) card(n); }
  function expandChain(n) { ancestors(n).forEach(function (a) { setOpen(a, true); }); }
  function clustersMode(on) {   // clusters: only domain + subdomain hubs, sized by note count; full: everything expanded
    S.nodes.forEach(function (n) { if (n.hub) S.open[n.id] = on ? n.hub === "domain" || n.hub === "root" : true; });
    push(); refreshStyle(); setTimeout(function () { fit(600); }, 900);
  }
  function syncButtons() {
    var allSubsClosed = !S.nodes.some(function (n) { return n.hub === "subdomain" && isOpen(n); }) && S.nodes.some(function (n) { return n.hub === "subdomain"; });
    var b = $("bv-clusters"); if (b) b.setAttribute("aria-pressed", allSubsClosed ? "true" : "false");
    // "Clear filters" shows only when there is something to clear (a hidden domain or type, hidden orphans or unresolved links, a search
    // highlight, a selection)
    var on = function (o) { return Object.keys(o || {}).some(function (k) { return o[k]; }); };
    var r = $("bv-reset"); if (r) r.hidden = !(on(S.off.domain) || on(S.off.type) || S.hideOrphans || !S.showStubs || (S.hits && on(S.hits)) || S.sel);
  }
  var clickTimer = null;
  // TASK-138: hold Space (3D only) and drag with the left button to PAN: the camera and its orbit target move together in the screen plane by
  // worldPerPixel (the point under the cursor follows the cursor). While Space is held the library never sees the pointer (our capture
  // handlers swallow it), so nodes are not picked, dragged or clicked; releasing Space returns to orbiting, now around the NEW focus point.
  // Right-drag and two-finger drag use OrbitControls' own screen-space pan. 2D panning is untouched.
  function panMode(on) {
    if (on && (S.mode !== "3d" || !S.view)) return;
    if (on === !!S.space) return;
    S.space = on; el.stage.classList.toggle("panning", on);
    if (on) stopRotate();
    if (!on) { S.panning = null; el.stage.classList.remove("grabbing"); }
  }
  function panBy(dx, dy) {
    var cam = S.view.camera(), c = S.view.controls(), e = cam.matrixWorld.elements;
    var dist = Math.hypot(cam.position.x - c.target.x, cam.position.y - c.target.y, cam.position.z - c.target.z);
    var m = Core.panDelta(dx, dy, [e[0], e[1], e[2]], [e[4], e[5], e[6]], Core.worldPerPixel(dist, cam.fov, size().h));
    cam.position.x += m[0]; cam.position.y += m[1]; cam.position.z += m[2]; c.target.x += m[0]; c.target.y += m[1]; c.target.z += m[2];
    if (c.update) c.update();
  }
  function onNode(n) {
    if (S.space || S.panMoved) return;
    var now = Date.now();
    if (S.lastClick && S.lastClick.id === n.id && now - S.lastClick.t < 380) {   // double-click: fly in (expanding the hub)
      clearTimeout(clickTimer); S.lastClick = null;
      if (hasKids(n) && !isOpen(n)) { setOpen(n, true); push(); }
      select(n.id, false); setTimeout(function () { flyTo(S.byId[n.id], true); }, 80); return;
    }
    S.lastClick = { id: n.id, t: now };
    if (!n.hub) { select(n.id, false); return; }
    clearTimeout(clickTimer);
    clickTimer = setTimeout(function () { toggle(n); select(n.id, false); }, 300);   // a single click on a hub opens / closes it
  }

  // ------------------------------------------------------------------ chips, legend, status
  function domainHubs() { return S.nodes.filter(function (n) { return n.hub === "domain"; }).sort(function (a, b) { return (b.count || 0) - (a.count || 0) || (a.title < b.title ? -1 : 1); }); }
  function primeColors() { domainHubs().forEach(function (n) { pal(dkOf(n)); }); typeCounts().forEach(function (kv) { pal(kv[0]); }); }
  function typeCounts() { var c = {}; S.nodes.forEach(function (n) { if (isNote(n) && !n.hub) { var k = n.type || "note"; c[k] = (c[k] || 0) + 1; } }); return Object.keys(c).sort(function (a, b) { return c[b] - c[a] || (a < b ? -1 : 1); }).map(function (k) { return [k, c[k]]; }); }
  function chips() {
    el.chips.textContent = "";
    domainHubs().slice(0, 14).forEach(function (hub) {
      var dk = dkOf(hub), b = h("button", "bv-chip"); b.type = "button"; b.setAttribute("aria-pressed", S.off.domain[dk] ? "false" : "true"); b.title = "Show or hide the " + hubLabel(hub) + " domain";
      var i = h("i"); setVar(i, rgb(pal(dk))); b.appendChild(i); b.appendChild(document.createTextNode(hubLabel(hub) + " ")); b.appendChild(h("small", "", String(hub.count || 0)));
      b.addEventListener("click", function () { S.off.domain[dk] = !S.off.domain[dk]; push(); refreshStyle(); });
      el.chips.appendChild(b);
    });
  }
  function hubName(dk) { var d = S.nodes.filter(function (n) { return n.hub === "domain" && dkOf(n) === dk; })[0]; return d ? hubLabel(d) : dk; }
  function legend() {
    el.legend.textContent = "";
    var items = S.colorBy === "type" ? typeCounts() : domainHubs().map(function (n) { return [dkOf(n), n.count]; });
    items.slice(0, 9).forEach(function (kv) { var s = h("span"); var i = h("i"); setVar(i, rgb(pal(kv[0]))); s.appendChild(i); s.appendChild(document.createTextNode(S.colorBy === "type" ? kv[0] : (hubName(kv[0])))); el.legend.appendChild(s); });
    if (S.nodes.some(function (n) { return n.stub; })) { var s2 = h("span"); var i2 = h("i"); setVar(i2, rgb(hex2rgb(css("--warn")))); s2.appendChild(i2); s2.appendChild(document.createTextNode("unresolved link")); el.legend.appendChild(s2); }
    if (S.nodes.some(function (n) { return n.virtual; })) { var s3 = h("span", "bv-virt"); s3.appendChild(document.createTextNode("◌ dashed ring = virtual hub (a folder with no hub note yet)")); el.legend.appendChild(s3); }
  }
  function status() {
    var c = S.counts || {}, t = (c.notes != null ? c.notes : noteCount()) + " notes · " + (c.edges != null ? c.edges : S.edges.filter(function (e) { return !e.struct; }).length) + " links";
    if (c.stubs) t += " · " + c.stubs + " unresolved";
    if (S.truncated && S.truncated.nodes) t += " · first " + noteCount() + " shown (capped)";
    if (S.updatedAt) t += " · updated " + (ago(S.updatedAt) || "now") + " ago";
    el.status.textContent = t;
  }

  // ------------------------------------------------------------------ selection and the detail card
  function select(id, fly) {
    S.sel = id && S.byId[id] ? id : null;
    refreshStyle(); syncButtons();
    if (!S.sel) { el.card.hidden = true; return; }
    var n = S.byId[S.sel]; reveal(n); card(n); if (fly) flyTo(n);
  }
  function reveal(n) {
    var changed = false;
    if (n.stub) { if (!S.showStubs) { S.showStubs = true; $("bv-stubs").setAttribute("aria-pressed", "true"); changed = true; } }
    else {
      ancestors(n).forEach(function (a) { if (!isOpen(a)) { setOpen(a, true); changed = true; } });
      if (S.off.domain[dkOf(n)]) { S.off.domain[dkOf(n)] = false; changed = true; }
      if (!n.hub) { if (S.off.type[n.type || "note"]) { S.off.type[n.type || "note"] = false; changed = true; } if (S.hideOrphans && n.deg === 0) { S.hideOrphans = false; $("bv-orphans").setAttribute("aria-pressed", "false"); changed = true; } }
    }
    if (changed) push();
  }
  function linkList(title, ids, hint) {
    var wrap = h("div"); wrap.appendChild(h("h4", "", title + " (" + ids.length + ")"));
    var ul = h("ul");
    ids.slice(0, 40).forEach(function (id) { var m = S.byId[id]; if (!m) return; var li = h("li"), b = h("button", "", (m.stub ? "⚠ " : "") + (m.hub ? "◎ " : "") + m.title); b.type = "button"; b.addEventListener("click", function () { select(id, true); }); li.appendChild(b); ul.appendChild(li); });
    if (!ids.length) { wrap.appendChild(h("p", "muted", hint || "none")); } else wrap.appendChild(ul);
    return wrap;
  }
  function uniq(a) { return a.filter(function (x, i) { return a.indexOf(x) === i; }); }
  function card(n) {
    el.card.textContent = "";
    var x = h("button", "x", "×"); x.type = "button"; x.setAttribute("aria-label", "Close"); x.addEventListener("click", function () { select(null); }); el.card.appendChild(x);
    el.card.appendChild(h("h3", "", n.title));
    if (!n.stub && !n.virtual && n.url) { var o = h("a", "open btn", "Open in Drive ↗"); o.href = n.url; o.target = "_blank"; o.rel = "noopener noreferrer"; el.card.appendChild(o); }
    var meta = h("div", "meta");
    if (n.stub) meta.appendChild(h("span", "bv-pill", "unresolved link"));
    else if (n.hub) {
      var lv = h("span", "bv-pill c", (n.hub === "root" ? "Root hub" : n.hub === "domain" ? "Domain hub" : "Subdomain hub") + (n.virtual ? " · virtual" : "")); setVar(lv, rgb(pal(dkOf(n)))); meta.appendChild(lv);
      meta.appendChild(h("span", "bv-pill", (n.count || 0) + " note" + (n.count === 1 ? "" : "s") + (n.subs ? " · " + n.subs + " sub-area" + (n.subs === 1 ? "" : "s") : "")));
    } else {
      var t = h("span", "bv-pill c", n.type); setVar(t, rgb(baseRGB(n))); meta.appendChild(t); if (n.domain) { var d = h("span", "bv-pill c", n.domain); setVar(d, rgb(pal(dkOf(n)))); meta.appendChild(d); }
      if (isConcept(n)) meta.appendChild(h("span", "bv-pill", "concept hub"));
      if (n.superseded) meta.appendChild(h("span", "bv-pill", "superseded")); if (n.modified) meta.appendChild(h("span", "bv-pill", "modified " + ago(n.modified) + " ago"));
      meta.appendChild(h("span", "bv-pill", (n.deg || 0) + " link" + (n.deg === 1 ? "" : "s")));
    }
    el.card.appendChild(meta);
    if (n.hub) {
      el.card.appendChild(h("p", "muted", n.virtual ? "This folder has no hub note yet, so the graph draws one. The librarian creates the real hub." : "A hub note: its links bring the notes of this area together."));
      if (hasKids(n)) { var tb = h("button", "primary", isOpen(n) ? "Collapse" : "Expand"); tb.type = "button"; tb.addEventListener("click", function () { toggle(n); card(S.byId[n.id]); }); el.card.appendChild(tb); }
      var kids = (S.kids[n.id] || []).map(function (i) { return S.byId[i]; }).filter(Boolean).sort(function (a, b) { return (b.hub ? 1 : 0) - (a.hub ? 1 : 0) || (b.count || b.deg || 0) - (a.count || a.deg || 0); }).map(function (m) { return m.id; });
      el.card.appendChild(linkList("Inside", kids, "nothing here yet"));
    } else if (n.stub) { el.card.appendChild(h("p", "muted", "No note with this name exists yet. These notes link to it:")); el.card.appendChild(linkList("Linked from", uniq(nbrIds(n.id)))); }
    else {
      var a = S.adj[n.id] || { out: [], in: [] };
      if (n.home && S.byId[n.home]) el.card.appendChild(linkList("Part of", [n.home]));
      el.card.appendChild(linkList("Links to", uniq(a.out))); el.card.appendChild(linkList("Linked from", uniq(a.in)));
    }
    el.card.hidden = false;
  }

  // ------------------------------------------------------------------ the right panel
  function bars(rows, total, colorFn, indent) {
    var wrap = h("div");
    rows.forEach(function (kv) { var r = h("div", "bv-bar" + (indent && kv[2] ? " sub" : "")); r.appendChild(h("span", "", kv[0])); r.appendChild(h("span", "muted", String(kv[1]))); var b = h("div", "b"), i = h("i"); i.style.width = Math.max(2, Math.round(100 * kv[1] / Math.max(1, total))) + "%"; setVar(i, colorFn(kv[0], kv[3])); b.appendChild(i); r.appendChild(b); wrap.appendChild(r); });
    return wrap;
  }
  function info() {
    var box = $("bv-info"); box.textContent = "";
    var notes = S.nodes.filter(function (n) { return isNote(n); }), stubs = S.nodes.filter(function (n) { return n.stub; }).length, real = S.edges.filter(function (e) { return !e.struct; }).length;
    var st = h("div", "bv-stats");
    [["notes", notes.length], ["links", real], ["unresolved", stubs]].forEach(function (kv) { var d = h("div"); d.appendChild(h("b", "", String(kv[1]))); d.appendChild(h("span", "", kv[0])); st.appendChild(d); });
    box.appendChild(st);
    if (!notes.length) return;
    box.appendChild(h("h4", "", "Structure"));
    var rows = [];
    S.nodes.filter(function (n) { return n.hub === "root"; }).forEach(function (r) { rows.push([hubLabel(r), r.count || 0, false, "root"]); });
    domainHubs().forEach(function (d) {
      rows.push([hubLabel(d) + (d.virtual ? " ◌" : ""), d.count || 0, false, dkOf(d)]);
      S.nodes.filter(function (m) { return m.hub === "subdomain" && m.home === d.id; }).sort(function (a, b) { return (b.count || 0) - (a.count || 0); }).slice(0, 6).forEach(function (m) { rows.push(["↳ " + hubLabel(m) + (m.virtual ? " ◌" : ""), m.count || 0, true, dkOf(m)]); });
    });
    var maxc = Math.max.apply(null, rows.map(function (r) { return r[1]; }).concat([1]));
    box.appendChild(bars(rows, maxc, function (k, dk) { return dk === "root" ? css("--fg") : rgb(pal(dk || k)); }, true));
    box.appendChild(h("h4", "", "Types")); box.appendChild(bars(typeCounts().slice(0, 10), notes.length, function (k) { return S.colorBy === "type" ? rgb(pal(k)) : css("--accent"); }));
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
    var recent = S.nodes.filter(function (n) { return isNote(n) && n.modified; }).sort(function (a, b) { return a.modified < b.modified ? 1 : -1; }).slice(0, 40);
    recent.forEach(function (n) { var li = noteList([n], function (m) { return (ago(m.modified) || "?") + " ago · " + (m.dname || ""); }).firstChild; rec.appendChild(li); });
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

  // ------------------------------------------------------------------ the overlay: hub rings and labels, note labels, live-update rings
  // TASK-137: the overlay is drawn RIGHT AFTER every WebGL render (the renderer's render() is wrapped), using the camera's own matrices,
  // so labels and rings sit exactly on the nodes of the frame the user sees (before, it ran on its own 30 fps clock and lagged).
  var Core = window.BrainVizCore;
  var ctx = el.labels.getContext("2d"), dpr = Math.min(window.devicePixelRatio || 1, 2), lastDraw = 0;
  var fader = Core ? new Core.LabelFader({ fadeMs: 150 }) : null, prevView = null, fastUntil = 0;
  function resizeOverlay() { var d = size(); el.labels.width = d.w * dpr; el.labels.height = d.h * dpr; }
  function resize() { var d = size(); resizeOverlay(); if (S.view) S.view.width(d.w).height(d.h); }
  var cam3 = null;   // {view, proj, w, h} for the current 3D frame
  function project(n) {
    if (!S.view || n.x == null) return null;
    if (S.mode === "3d" && cam3 && Core) {   // refuses points behind the camera and clipped by near/far (a plain divide would mirror them)
      var q = Core.projectPoint(cam3.view, cam3.proj, cam3.w, cam3.h, n.x, n.y, n.z || 0);
      return q ? { x: q.x, y: q.y, w: q.w } : null;
    }
    var p = S.mode === "3d" ? S.view.graph2ScreenCoords(n.x, n.y, n.z || 0) : S.view.graph2ScreenCoords(n.x, n.y);
    return p && isFinite(p.x) ? p : null;
  }
  function pxPerUnit(p, n) {   // screen pixels per world unit around a node
    if (S.mode === "2d") return S.view.zoom();
    if (cam3 && Core && p.w) return Core.pxPerUnit(cam3.proj, cam3.h, p.w);
    return 1;
  }
  function levelOf(n) { return n.hub === "root" ? "root" : n.hub === "domain" ? "domain" : n.hub === "subdomain" ? "subdomain" : isConcept(n) ? "concept" : "note"; }
  function drawOverlay(now) {
    if (!S.view) return; lastDraw = now;
    var d = size(); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, d.w, d.h);
    cam3 = null; var fast = false;
    if (S.mode === "3d") {
      var cam = S.view.camera(), view = cam.matrixWorldInverse.elements, proj = cam.projectionMatrix.elements;
      cam3 = { view: view, proj: proj, w: d.w, h: d.h };
      var moved = prevView ? Core.cameraDelta(prevView.m, view) / Math.max(1, now - prevView.t) * 16.7 : 0;   // per 60 Hz frame
      if (moved > 0.03) fastUntil = now + 140;   // the camera is moving fast: only hub labels, so notes' labels do not flicker
      fast = now < fastUntil; prevView = { m: Array.prototype.slice.call(view), t: now };
    }
    var light = isLight(), fg = css("--fg"), halo = light ? "rgba(255,255,255,0.88)" : "rgba(11,13,18,0.82)", i, p, z = zoomLevel(), dim = dimmed();
    ctx.textBaseline = "middle"; ctx.textAlign = "center"; ctx.lineJoin = "round";
    var hubsDraw = [], cands = [], text = {};
    S.nodes.forEach(function (n) { if (S.visIds[n.id] && n.x != null && n.hub) hubsDraw.push(n); });
    hubsDraw.sort(function (a, b) { return a.id < b.id ? -1 : 1; });   // a fixed order: the draw never depends on array order
    for (i = 0; i < hubsDraw.length; i++) {   // hub rings (solid = a real hub note, dashed = virtual); the labels go through the fader below
      var hb = hubsDraw[i]; p = project(hb); if (!p || p.x < -80 || p.y < -40 || p.x > d.w + 80 || p.y > d.h + 40) continue;
      var rad = worldRadius(hb) * pxPerUnit(p, hb) + 3, col = baseRGB(hb), fade = hb.sys ? 0.45 : 1;
      if (dim && !inFocus(hb)) fade *= 0.25;
      ctx.beginPath(); ctx.arc(p.x, p.y, rad, 0, 6.2832); ctx.lineWidth = hb.hub === "root" ? 2.6 : hb.hub === "domain" ? 2 : 1.4; ctx.strokeStyle = rgb(col, 0.85 * fade);
      if (hb.virtual) ctx.setLineDash([4, 3]); ctx.stroke(); ctx.setLineDash([]);
      if (hb.hub === "subdomain" && z < 0.55) continue;
      var big = hb.hub === "domain" || hb.hub === "root", txt = (big ? hubLabel(hb).toUpperCase() : hubLabel(hb)) + " · " + (hb.count || 0) + (isOpen(hb) || !hasKids(hb) ? "" : " ▸");
      ctx.font = (big ? "700 14px" : "600 12px") + " -apple-system, Inter, system-ui, sans-serif";
      var w = ctx.measureText(txt).width + 8;
      cands.push({ id: hb.id, level: levelOf(hb), deg: hb.count || 0, rect: { x: p.x - w / 2, y: p.y + rad + 2, w: w, h: big ? 18 : 16 } });
      text[hb.id] = { t: txt, x: p.x, y: p.y + rad + 11, big: big, col: col, fade: fade, font: ctx.font, hub: true };
    }
    var want = [], seen = {};
    function add(n) { if (n && !seen[n.id] && !n.hub) { seen[n.id] = 1; want.push(n); } }
    if (S.sel) { add(S.byId[S.sel]); nbrIds(S.sel).slice(0, 14).forEach(function (id) { add(S.byId[id]); }); }
    if (S.hits) Object.keys(S.hits).slice(0, 12).forEach(function (id) { add(S.byId[id]); });
    if (!S.sel) {
      S.nodes.forEach(function (n) { if (isConcept(n) && S.visIds[n.id] && z >= 1.35) add(n); });   // concept hubs at mid zoom
      if (z >= 3) { var near = S.nodes.filter(function (n) { return S.visIds[n.id] && isNote(n) && !n.hub; }).sort(function (a, b) { return (b.deg || 0) - (a.deg || 0) || (a.id < b.id ? -1 : 1); }).slice(0, 80); near.forEach(add); }   // notes when zoomed in
      S.labelNodes.forEach(add);
    }
    ctx.font = "500 11.5px -apple-system, Inter, system-ui, sans-serif";
    for (i = 0; i < want.length; i++) {
      var n = want[i]; if (!S.visIds[n.id]) continue; p = project(n); if (!p || p.x < -20 || p.y < -10 || p.x > d.w + 20 || p.y > d.h + 10) continue;
      var t = n.title.length > 34 ? n.title.slice(0, 33) + "…" : n.title, w2 = ctx.measureText(t).width + 6;
      var lvl = n.id === S.sel ? "root" : levelOf(n);   // the selected note always keeps its label
      cands.push({ id: n.id, level: lvl, deg: n.deg || 0, rect: { x: p.x - w2 / 2, y: p.y + 7, w: w2, h: 15 } });
      text[n.id] = { t: t, x: p.x, y: p.y + 14, font: "500 11.5px -apple-system, Inter, system-ui, sans-serif" };
    }
    var items = fader ? fader.update(cands, now, { fast: fast }) : cands.map(function (c) { return { id: c.id, alpha: 1, rect: c.rect }; });
    ctx.lineWidth = 3;
    items.forEach(function (it) {
      var tx = text[it.id]; if (!tx) return;   // faded out: its node left the screen or the set; nothing to anchor the text to
      ctx.font = tx.font; ctx.lineWidth = tx.big ? 4 : 3; ctx.strokeStyle = halo; ctx.globalAlpha = it.alpha; ctx.strokeText(tx.t, tx.x, tx.y);
      ctx.globalAlpha = it.alpha * (tx.hub ? 0.95 * tx.fade : 1); ctx.fillStyle = tx.big ? rgb(tx.col) : fg; ctx.fillText(tx.t, tx.x, tx.y); ctx.globalAlpha = 1;
    });
    // glow rings for what the indexer just changed, and fading ghosts for what it removed
    var ids = Object.keys(S.glow);
    for (i = 0; i < ids.length; i++) {
      var g = S.glow[ids[i]], k = (now - g.t0) / 2600; if (k >= 1) { delete S.glow[ids[i]]; continue; }
      var gn = S.byId[ids[i]]; p = gn && S.visIds[gn.id] ? project(gn) : null; if (!p) continue;
      var e = reduced ? 0.35 : 1 - Math.pow(1 - k, 3); ctx.beginPath(); ctx.arc(p.x, p.y, 6 + 30 * e, 0, 6.2832); ctx.lineWidth = 2.2 * (1 - k) + 0.4; ctx.strokeStyle = rgb(g.c, 0.9 * (1 - k)); ctx.stroke();
      ctx.beginPath(); ctx.arc(p.x, p.y, 4 + 3 * (1 - k), 0, 6.2832); ctx.fillStyle = rgb(g.c, 0.85 * (1 - k)); ctx.fill();
    }
    S.ghosts = S.ghosts.filter(function (gh) { var k2 = (now - gh.t0) / 1400; if (k2 >= 1) return false; var q = project({ x: gh.x, y: gh.y, z: gh.z }); if (!q) return true;
      ctx.beginPath(); ctx.arc(q.x, q.y, 22 * (1 - k2) + 2, 0, 6.2832); ctx.lineWidth = 2; ctx.strokeStyle = rgb(gh.c, 0.8 * (1 - k2)); ctx.setLineDash([4, 3]); ctx.stroke(); ctx.setLineDash([]); return true; });
  }
  function frame(now) {   // the fallback clock: the renderer hooks draw the overlay in step with every render; this only fills the gaps (idle, hidden tabs)
    requestAnimationFrame(frame);
    if (document.hidden || !S.view) return;
    var hooked = S.view.__bvHooked, idle = now - lastDraw;
    if (hooked ? idle > 250 : true) drawOverlay(now);
  }
  function hookRender(g, mode) {   // draw the overlay immediately after each render of the viewer
    try {
      if (mode === "3d") {
        var rd = g.renderer();
        if (rd && !rd.__bvWrapped) { var orig = rd.render; rd.render = function () { var out = orig.apply(this, arguments); try { if (S.needSolid > 0) { S.needSolid--; solidify(); } keepDepthRange(g); drawOverlay(performance.now()); } catch (e) { /* never break rendering */ } return out; }; rd.__bvWrapped = true; g.__bvHooked = true; }
      } else if (g.onRenderFramePost) { g.onRenderFramePost(function () { try { drawOverlay(performance.now()); } catch (e) { /* ignore */ } }); g.__bvHooked = true; }
    } catch (e) { /* the rAF fallback still draws */ }
  }

  // ------------------------------------------------------------------ live updates
  function flash(ids, color) { var now = performance.now(); ids.forEach(function (id) { var n = S.byId[id]; if (n && !n.hub) S.glow[id] = { t0: now, c: color }; }); }
  function applyDelta(d) {
    var now = performance.now();
    (d.nodes_removed || []).forEach(function (id) { var n = S.byId[id]; if (n && n.x != null && !n.virtual) S.ghosts.push({ x: n.x, y: n.y, z: n.z || 0, t0: now, c: baseRGB(n) }); delete S.byId[id]; delete S.pos[id]; if (S.sel === id) { S.sel = null; el.card.hidden = true; } });
    S.nodes = S.nodes.filter(function (n) { return S.byId[n.id]; });
    var ek = function (e) { return e.s + "\u0001" + e.t + "\u0001" + e.rel + "\u0001" + (e.kind || ""); };
    var dead = {}; (d.edges_removed || []).forEach(function (e) { dead[ek(e)] = 1; });
    S.edges = S.edges.filter(function (e) { return !dead[ek(e)] && S.byId[e.s] && S.byId[e.t]; });
    var have = {}; S.edges.forEach(function (e) { have[ek(e)] = 1; });
    var addIds = [], chgIds = [];
    (d.nodes_added || []).forEach(function (n) { if (S.byId[n.id]) return; var o = Object.assign({}, n); S.byId[n.id] = o; S.nodes.push(o); addIds.push(n.id); });
    (d.nodes_changed || []).forEach(function (n) { var o = S.byId[n.id]; if (o) { Object.assign(o, n); chgIds.push(n.id); } });
    (d.edges_added || []).forEach(function (e) { if (S.byId[e.s] && S.byId[e.t] && !have[ek(e)]) { have[ek(e)] = 1; S.edges.push(e); } });
    realDegrees(); syncOpen();
    addIds.forEach(function (id) {   // a new node starts AT its parent hub, so it grows out of its cluster instead of flying in from nowhere
      var n = S.byId[id], home = n.home ? S.byId[n.home] : null;
      if (home && home.x != null) jitter(n, home, n.hub ? 40 : 6);
      else { var nb = nbrIds(id).map(function (i) { return S.byId[i]; }).filter(function (m) { return m && m.x != null; })[0]; if (nb) jitter(n, nb, 12); else seedAll(); }
    });
    S.counts = d.counts || S.counts; S.truncated = d.truncated || S.truncated; S.updatedAt = new Date().toISOString();
    push(); panels(); if (S.sel && S.byId[S.sel]) card(S.byId[S.sel]);
    flash(addIds, hex2rgb(css("--ok"))); flash(chgIds, hex2rgb(css("--accent")));
    if (S.view && (addIds.length || (d.nodes_removed || []).length)) { try { if (S.interacting) S.pendingReheat = true; else S.view.d3ReheatSimulation(); } catch (e) { /* ignore */ } }
    document.dispatchEvent(new CustomEvent("bv:delta", { detail: { added: addIds.length, changed: chgIds.length, removed: (d.nodes_removed || []).length } }));
  }
  function stream() {
    if (!window.Live) return;
    window.Live.stream(root.getAttribute("data-stream"), {
      hello: function () { el.live.className = "live-dot on"; el.live.title = "live: updates arrive as the indexer changes the graph"; },
      delta: function (e) { try { applyDelta(JSON.parse(e.data)); } catch (x) { /* ignore a bad frame */ } },
      resync: function () { load(true); },
      onBack: function () { load(true); },
      onDown: function () { el.live.className = "live-dot err"; el.live.title = "reconnecting…"; }
    });
  }

  // ------------------------------------------------------------------ loading
  var NOT_SET_UP = ["no_token", "token_file", "unauthorized", "bad_url"];
  function fail(text, retry, reason) {
    el.msg.hidden = false; el.msg.textContent = "";
    var b = h("div");
    if (NOT_SET_UP.indexOf(reason) >= 0) {  // words for a person first; the builder's words on request
      b.appendChild(h("b", "", "The Brain is not connected"));
      b.appendChild(h("p", "", "Its key is set up on the Mac Mini, where the hub runs."));
      var d = h("details"); d.appendChild(h("summary", "", "Details")); d.appendChild(h("p", "", text)); b.appendChild(d);
    } else { b.appendChild(h("b", "", "Graph unavailable")); b.appendChild(h("p", "", text)); }
    if (retry) { var r = h("button", "primary", "Try again"); r.type = "button"; r.addEventListener("click", function () { load(false); }); b.appendChild(r); }
    el.msg.appendChild(b);
  }
  function load(resync) {
    if (!resync) { el.msg.hidden = false; el.msg.textContent = "Loading the graph…"; }
    return fetch(root.getAttribute("data-graph"), { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (v) {
        if (!v.ok || !v.graph) { fail((v.reason_text || "the Brain could not be read") + ".", true, v.reason); return; }
        ingest(v.graph); S.updatedAt = new Date(Date.now() - (v.age_s || 0) * 1000).toISOString();
        if (!S.nodes.length) { el.msg.hidden = false; el.msg.textContent = "The Brain has no notes yet."; }
        else el.msg.hidden = true;
        if (!S.view) setMode(S.mode); else push();
        panels();
      })
      .catch(function () { fail("the console could not reach the hub.", true); });
  }

  // ------------------------------------------------------------------ toolbar, search, keys
  $("bv-view").addEventListener("click", function () {  // a phone shows the view choices only on request
    var bar = this.parentNode, open = !bar.classList.contains("open");
    bar.classList.toggle("open", open); this.setAttribute("aria-expanded", open ? "true" : "false");
  });
  function press(id, fn) { var b = $(id); if (!b) return; b.addEventListener("click", function () { var on = b.getAttribute("aria-pressed") !== "true"; b.setAttribute("aria-pressed", on); fn(on); }); }
  $("bv-3d").addEventListener("click", function () { setMode("3d"); }); $("bv-2d").addEventListener("click", function () { setMode("2d"); });
  root.querySelectorAll("[data-color]").forEach(function (b) { b.addEventListener("click", function () {
    S.colorBy = b.getAttribute("data-color"); store.set("color", S.colorBy);
    root.querySelectorAll("[data-color]").forEach(function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); }); legend(); refreshStyle(); info(); }); });
  root.querySelectorAll("[data-color]").forEach(function (x) { x.setAttribute("aria-pressed", x.getAttribute("data-color") === S.colorBy ? "true" : "false"); });
  press("bv-size", function (on) { S.sizeByLinks = on; refreshStyle(); });
  press("bv-orphans", function (on) { S.hideOrphans = on; push(); });
  press("bv-stubs", function (on) { S.showStubs = on; push(); });
  press("bv-struct", function (on) { S.showStruct = on; store.set("struct", on ? "1" : "0"); push(); });
  press("bv-clusters", function (on) { clustersMode(on); });
  $("bv-struct").setAttribute("aria-pressed", S.showStruct ? "true" : "false");
  $("bv-focus").addEventListener("click", function () { recentre(); });
  // one "reset focus" for both views: recentre and fit; in 2D it also turns the picture back (the old separate "Reset view")
  function recentre() { if (on2d() && S.rot && (S.rot.a || S.rot.tx || S.rot.ty)) resetView(); else resetFocus(900); }
  $("bv-relayout").addEventListener("click", function () {   // forget the saved layout and let the brain unfold again
    store.del(POS_KEY); S.pos = {}; S.settled = false; S.fitted = false; S.rot = { a: 0, tx: 0, ty: 0 };
    S.nodes.forEach(function (n) { delete n.x; delete n.y; delete n.z; delete n.vx; delete n.vy; delete n.vz; });
    seedAll(); S.settled = false; if (S.view) { makeView(S.mode); push(); } setTimeout(function () { fit(700); }, 2500);
  });
  $("bv-reset").addEventListener("click", function () { S.off = { domain: {}, type: {} }; S.hideOrphans = false; S.showStubs = true; S.hits = null; S.sel = null; el.card.hidden = true;
    $("bv-orphans").setAttribute("aria-pressed", "false"); $("bv-stubs").setAttribute("aria-pressed", "true"); push(); refreshStyle(); resetFocus(700); });
  root.addEventListener("click", function (e) {
    var row = e.target.closest && e.target.closest(".bv-hit"); if (!row || e.target.closest("a")) return;
    var id = row.getAttribute("data-id"); if (id && S.byId[id]) { S.hits = {}; S.hits[id] = 1; select(id, true); var res = $("brain-results"); if (res) res.textContent = ""; }
  });
  document.body.addEventListener("htmx:afterSettle", function () {
    var rows = root.querySelectorAll("#brain-results .bv-hit"), hits = {}, first = null;
    rows.forEach(function (r) { var id = r.getAttribute("data-id"); if (id && S.byId[id]) { hits[id] = 1; if (!first) first = id; } });
    S.hits = first ? hits : null; refreshStyle(); syncButtons();
    if (first) { var n = S.byId[first]; reveal(n); flyTo(n); }
  });
  document.addEventListener("keydown", function (e) {
    var t = e.target, typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
    if (e.key === "Escape") { S.hits = null; if (S.sel) select(null); else { refreshStyle(); syncButtons(); } var res = $("brain-results"); if (res && !typing) res.textContent = ""; return; }
    if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "f") recentre(); else if (e.key === "3") setMode("3d"); else if (e.key === "2") setMode("2d");
  });
  // TASK-138: Space = pan mode, but only over the graph and never while typing (so the page does not scroll and the composer keeps its spaces)
  el.stage.addEventListener("pointerenter", function () { S.over = true; }); el.stage.addEventListener("pointerleave", function () { S.over = false; });
  document.addEventListener("keydown", function (e) {
    if (e.code !== "Space" && e.key !== " ") return;
    var t = e.target, act = Core.spaceAction({ over: !!S.over, typing: Core.isTypingTarget(t && t.tagName, t && t.isContentEditable), repeat: e.repeat, mode: S.mode, mods: e.ctrlKey || e.metaKey || e.altKey });
    if (act === "ignore") return;
    e.preventDefault(); if (act === "press") panMode(true);
  });
  document.addEventListener("keyup", function (e) { if ((e.code === "Space" || e.key === " ") && S.space) { e.preventDefault(); panMode(false); } });
  window.addEventListener("blur", function () { panMode(false); });
  function swallow(e) { e.stopImmediatePropagation(); e.preventDefault(); }
  el.stage.addEventListener("pointerdown", function (e) {
    S.pd = { x: e.clientX, y: e.clientY }; S.panMoved = false;
    if (S.space && S.mode === "3d" && e.button === 0 && e.target === el.canvas.querySelector("canvas")) { swallow(e); S.panning = { x: e.clientX, y: e.clientY }; el.stage.classList.add("grabbing"); }
  }, true);
  el.stage.addEventListener("mousedown", function (e) { if (S.space && S.mode === "3d" && e.button === 0) swallow(e); }, true);
  el.stage.addEventListener("pointermove", function (e) {
    if (S.pd && S.space && Math.hypot(e.clientX - S.pd.x, e.clientY - S.pd.y) > 3) S.panMoved = true;
    if (S.panning) { swallow(e); panBy(e.clientX - S.panning.x, e.clientY - S.panning.y); S.panning = { x: e.clientX, y: e.clientY }; }
    else if (S.space && S.mode === "3d") e.stopImmediatePropagation();   // no hover tooltips while panning
  }, true);
  el.stage.addEventListener("click", function (e) { if (S.space || S.panMoved) swallow(e); }, true);
  window.addEventListener("pointerup", function () { el.stage.classList.remove("grabbing"); S.panning = null; S.pd = null; }, { passive: true });
  // ------------------------------------------------------------------ 2D: drag pans, right-drag turns (3D keeps its own controls)
  var G2 = { drag: null, touches: {}, pinch: null, panWheelAt: -1e9, redraw: null };
  function on2d() { return S.mode === "2d" && !!S.view && !!Core; }
  function controls2d(on) {
    el.canvas.classList.toggle("two-d", on);
    if (on) { el.canvas.tabIndex = 0; el.canvas.setAttribute("aria-label", "Knowledge graph. Q and E rotate, arrow keys pan"); }
    else { el.canvas.removeAttribute("tabindex"); el.canvas.setAttribute("aria-label", "Knowledge graph"); }
    var t = $("bv-hint2d"); if (t) t.hidden = !on;
    G2.drag = null; G2.pinch = null; G2.touches = {};
  }
  function redraw2d() {   // the layout is frozen while it is being moved: ask for frames for a moment
    if (!on2d()) return;
    S.view.autoPauseRedraw(false); clearTimeout(G2.redraw);
    G2.redraw = setTimeout(function () { if (on2d()) S.view.autoPauseRedraw(true); }, 250);
  }
  function at(e) { var r = el.canvas.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; }
  function middle() { var r = el.canvas.getBoundingClientRect(); return { x: r.width / 2, y: r.height / 2 }; }
  function turnView(d) {   // the picture turns about the middle of the screen
    if (!on2d() || !d) return;
    var t = Core.turnPicture(S.view.graphData().nodes, S.rot, S.view.centerAt(), d);
    S.rot = t.rot; S.view.centerAt(t.centre.x, t.centre.y); S.userMoved = true; redraw2d();
  }
  function panView(dx, dy) {   // the graph follows the pointer
    if (!on2d()) return;
    var z = S.view.zoom(), c = S.view.centerAt(); S.view.centerAt(c.x - dx / z, c.y - dy / z); S.userMoved = true; redraw2d();
  }
  function zoomAbout(k, p) {   // pinch: the graph point under p stays under p
    var before = S.view.screen2GraphCoords(p.x, p.y); S.view.zoom(S.view.zoom() * k);
    var after = S.view.screen2GraphCoords(p.x, p.y), c = S.view.centerAt(); S.view.centerAt(c.x + before.x - after.x, c.y + before.y - after.y); redraw2d();
  }
  function onADot(p) {
    var g = S.view.screen2GraphCoords(p.x, p.y);
    return !!Core.hitNode(S.view.graphData().nodes, g.x, g.y, worldRadius, 2 / S.view.zoom());
  }
  function resetView() {   // the original orientation, then everything in view
    if (!on2d()) return;
    var r = S.rot; S.view.graphData().nodes.forEach(function (n) {
      if (n.x != null) { var q = Core.unRigid(r, n.x, n.y); n.x = q.x; n.y = q.y; }
      if (n.fx != null && n.fy != null) { var f = Core.unRigid(r, n.fx, n.fy); n.fx = f.x; n.fy = f.y; }
    });
    S.rot = { a: 0, tx: 0, ty: 0 }; redraw2d(); resetFocus(500);
  }
  function two() { return Object.keys(G2.touches).slice(0, 2).map(function (k) { return G2.touches[k]; }); }
  function spread(t) { return { d: Math.hypot(t[0].x - t[1].x, t[0].y - t[1].y), x: (t[0].x + t[1].x) / 2, y: (t[0].y + t[1].y) / 2, a: Math.atan2(t[1].y - t[0].y, t[1].x - t[0].x) }; }
  el.stage.addEventListener("pointerdown", function (e) {   // after the handler above, which resets S.panMoved
    if (!on2d() || e.target !== el.canvas.querySelector("canvas")) return;
    var p = at(e), turn = e.button === 2 || (e.button === 0 && e.ctrlKey);   // right-drag (or Control+drag) turns, left-drag pans
    el.canvas.classList.add("by-pointer"); el.canvas.focus({ preventScroll: true });   // focused for the keys, with no ring after a click or touch
    if (e.pointerType === "touch") {
      G2.touches[e.pointerId] = p;
      if (Object.keys(G2.touches).length > 1) { G2.drag = null; G2.pinch = spread(two()); S.panMoved = true; return; }
    }
    if (turn) G2.drag = { id: e.pointerId, pan: false, start: p, last: p };
    else if (e.button === 0 && !onADot(p)) G2.drag = { id: e.pointerId, pan: true, start: p, last: p };   // on a node: the library drags it
  }, true);
  window.addEventListener("pointermove", function (e) {
    if (!on2d()) return;
    if (G2.touches[e.pointerId]) G2.touches[e.pointerId] = at(e);
    if (G2.pinch && Object.keys(G2.touches).length > 1) {
      var now = spread(two()), was = G2.pinch; panView(now.x - was.x, now.y - was.y); if (was.d > 0 && now.d > 0) zoomAbout(now.d / was.d, now);
      var da = now.a - was.a; if (da > Math.PI) da -= 2 * Math.PI; else if (da < -Math.PI) da += 2 * Math.PI; if (Math.abs(da) > 0.002) turnView(da);   // two-finger twist rotates (touch has no right button)
      G2.pinch = now; return;
    }
    var g = G2.drag; if (!g || g.id !== e.pointerId) return;
    var p = at(e);
    if (!g.moved && Math.hypot(p.x - g.start.x, p.y - g.start.y) <= 4) return;   // a click, not a drag
    g.moved = true; S.panMoved = true; el.stage.classList.add("grabbing");
    if (g.pan) panView(p.x - g.last.x, p.y - g.last.y);
    else { var c = middle(); if (Math.hypot(p.x - c.x, p.y - c.y) > 12) turnView(Core.sweep(c.x, c.y, g.last.x, g.last.y, p.x, p.y)); }   // at the middle the angle is noise
    g.last = p;
  });
  ["pointerup", "pointercancel"].forEach(function (ev) { window.addEventListener(ev, function (e) {
    delete G2.touches[e.pointerId]; if (Object.keys(G2.touches).length < 2) G2.pinch = null;
    if (G2.drag && G2.drag.id === e.pointerId) G2.drag = null;
  }); });
  el.canvas.addEventListener("contextmenu", function (e) { if (on2d()) e.preventDefault(); });
  el.stage.addEventListener("wheel", function (e) {
    if (!on2d() || !el.canvas.contains(e.target)) return;
    var now = performance.now(); if (!Core.wheelIsPan(e, G2.panWheelAt, now)) return;   // zoom: the library's own
    e.preventDefault(); e.stopPropagation(); G2.panWheelAt = now; panView(-e.deltaX, -e.deltaY);
  }, { capture: true, passive: false });
  el.canvas.addEventListener("blur", function () { el.canvas.classList.remove("by-pointer"); });
  el.canvas.addEventListener("keydown", function (e) {
    if (!on2d() || e.metaKey || e.ctrlKey || e.altKey) return;
    el.canvas.classList.remove("by-pointer");   // from the keyboard on, the ring shows where the keys go
    var k = e.key.toLowerCase(), step = 60, pan = { arrowleft: [step, 0], arrowright: [-step, 0], arrowup: [0, step], arrowdown: [0, -step] }[k];
    if (k === "q") turnView(-Math.PI / 12); else if (k === "e") turnView(Math.PI / 12); else if (pan) panView(pan[0], pan[1]); else return;
    e.preventDefault();
  });
  if ($("bv-hint2d") && window.matchMedia && matchMedia("(pointer: coarse)").matches) $("bv-hint2d").textContent = "Drag to rotate · two fingers to pan and zoom";
  // the one-time hint
  (function () {
    var hint = $("bv-hint"); if (!hint || S.mode === "2d" || store.get("hint138") === "1") return;   // 2D has its own line
    var touch = window.matchMedia && matchMedia("(pointer: coarse)").matches;
    $("bv-hint-text").textContent = touch ? "Two fingers to pan · ⌖ resets the focus" : "Hold Space to pan · F to reset focus";
    hint.hidden = false; var done = function () { hint.hidden = true; store.set("hint138", "1"); };
    $("bv-hint-x").addEventListener("click", done); setTimeout(done, 14000);
  })();
  // the Librarian chat: Enter sends, Shift+Enter is a new line; the feed is live through the dashboard stream
  document.addEventListener("keydown", function (e) {
    var t = e.target; if (!t || t.tagName !== "TEXTAREA" || t.closest("#lib-form") == null) return;
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); var f = $("lib-form"); if (f.requestSubmit) f.requestSubmit(); else f.dispatchEvent(new Event("submit", { cancelable: true })); }
  });
  document.addEventListener("submit", function (e) {
    var f = e.target; if (!f || f.id !== "lib-form") return; e.preventDefault();
    var ta = f.querySelector("textarea"), res = $("lib-result"), body = ta.value, atts = f.__attachments ? f.__attachments() : []; if (!body.trim() && !atts.length) return;
    var data = new URLSearchParams(); data.set("body", body); atts.forEach(function (a) { data.append("attachments", a); });
    fetch(f.action, { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded" }, body: data.toString() })
      .then(function (r) { return r.json(); }).then(function (v) { res.textContent = v.ok ? "" : v.text; res.className = v.ok ? "muted" : "err"; if (v.ok) { ta.value = ""; if (f.__composerClear) f.__composerClear(); } })
      .catch(function () { res.textContent = "not sent: the hub did not answer"; res.className = "err"; });
  });
  function libFeed() {
    var feed = $("lib-feed"); if (!feed || feed.__live || !window.Live) return; feed.__live = true;
    feed.scrollTop = feed.scrollHeight;
    var room = feed.getAttribute("data-room");
    window.Live.stream("/dashboard/stream", { message: function (e) {
      var m; try { m = JSON.parse(e.data); } catch (x) { return; } if (m.room_id !== room) return;
      var empty = feed.querySelector(".empty"); if (empty) empty.remove();
      if (feed.querySelector("[data-id='" + m.id + "']")) return; feed.appendChild(window.Chat.bubble(m));  // chat.js enhances it; the feed keeps its last 80
      while (feed.querySelectorAll(":scope > li.msg").length > 80) { var f0 = feed.querySelector(":scope > li.msg"); if (f0) f0.remove(); else break; }
    } });
  }
  document.body.addEventListener("htmx:afterSettle", libFeed);
  document.body.addEventListener("htmx:afterSwap", function (e) { var d = $("lib-status"); var dot = $("bv-lib-dot"); if (d && dot && e.target === d) { var s = d.querySelector(".dot"); if (s) dot.className = s.className; } });

  // theme changes recolor everything
  new MutationObserver(function () { palCache = {}; refreshStyle(); legend(); chips(); info(); }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  if (window.ResizeObserver) new ResizeObserver(function () { resize(); }).observe(el.stage); else window.addEventListener("resize", resize);
  ["pointerdown", "wheel", "touchstart"].forEach(function (ev) { el.canvas.addEventListener(ev, function () { S.userMoved = true; interactStart(); if (ev === "wheel") interactEnd(); }, { passive: true }); });
  ["pointerup", "pointercancel", "touchend"].forEach(function (ev) { window.addEventListener(ev, function () { if (S.interacting) interactEnd(); }, { passive: true }); });
  window.__bv = { turnView: turnView, panView: panView, resetView: resetView, resetFocus: resetFocus, panMode: panMode, state: S, select: select, fit: fit, setMode: setMode, applyDelta: applyDelta, toggle: function (id) { var n = S.byId[id]; if (n) toggle(n); }, clusters: clustersMode, zoomLevel: zoomLevel };  // for the QA scripts
  // the shell is leaving this screen (nav.js): let go of the graph and its WebGL context
  document.addEventListener("hub:leave", function () { if (S.view && S.view._destructor) { try { S.view._destructor(); } catch (e) { /* already gone */ } } S.view = null; });
  resizeOverlay(); requestAnimationFrame(frame); setInterval(status, 5000);
  $("bv-3d").setAttribute("aria-pressed", S.mode === "3d"); $("bv-2d").setAttribute("aria-pressed", S.mode === "2d");
  load(false).then(function () { if (!root.isConnected) return; stream(); libFeed(); });
})();
