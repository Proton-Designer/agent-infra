/* Team hierarchy model for the new-team wizard (TASK-161): pure functions, no DOM, no network.
   A team is a list of members [{key, role_key, role_title, parent, model, effort}] where `parent` is the INDEX of the member
   it reports to (null for the lead): the shape the teams API takes. Everything that draws the tree goes through layout(), which
   works from the parent links only. The ORDER of the array never decides where a box is drawn. */
(function (root) {
  "use strict";
  var T = {}, seq = 0;
  var MAX_MEMBERS = 40;  // hub/teams/service.py MAX_MEMBERS
  T.MAX_MEMBERS = MAX_MEMBERS;
  T.MODELS = ["fable", "opus", "sonnet", "haiku"];
  T.EFFORTS = ["low", "medium", "high", "max"];

  function key() { seq += 1; return "m" + seq; }
  function copy(ms) { return ms.map(function (m) { return Object.assign({}, m); }); }
  function make(role_key, title, parent, model, effort) {
    return { key: key(), role_key: role_key, role_title: title, parent: parent, model: model, effort: effort || "high" };
  }

  T.rootIndex = function (ms) { for (var i = 0; i < ms.length; i++) if (ms[i].parent == null) return i; return -1; };
  T.kids = function (ms, i) { var o = []; for (var j = 0; j < ms.length; j++) if (ms[j].parent === i) o.push(j); return o; };
  // is b below a (a child, grandchild, ...)?
  T.isDesc = function (ms, a, b) {
    var n = 0;
    for (var p = ms[b].parent; p != null && n <= ms.length; p = ms[p].parent, n++) { if (p === a) return true; }
    return false;
  };
  // depth-first order, children in array order among their siblings: [{i, depth}]
  T.dfs = function (ms) {
    var out = [];
    (function walk(i, d) { out.push({ i: i, depth: d }); T.kids(ms, i).forEach(function (k) { walk(k, d + 1); }); })(T.rootIndex(ms), 0);
    return ms.length ? out : [];
  };

  // who may member i report to: anyone but itself and its own descendants; the lead reports to nobody here
  T.validParents = function (ms, i) {
    if (ms[i].parent == null) return [];
    var o = [];
    for (var j = 0; j < ms.length; j++) if (j !== i && !T.isDesc(ms, i, j)) o.push(j);
    return o;
  };
  T.reparent = function (ms, i, p) {
    if (ms[i].parent == null) return { ok: false, why: "The lead stays at the top." };
    if (p === i) return { ok: false, why: "Nobody can report to themselves." };
    if (p == null || p < 0 || p >= ms.length) return { ok: false, why: "No such person." };
    if (T.isDesc(ms, i, p)) return { ok: false, why: "That would put " + (ms[i].role_title || "this person") + " under their own report." };
    var out = copy(ms); out[i].parent = p;
    return { ok: true, members: out };
  };
  T.addChild = function (ms, p, spec) {
    if (ms.length >= MAX_MEMBERS) return { ok: false, why: "A team has at most " + MAX_MEMBERS + " agents." };
    var out = copy(ms), s = spec || {};
    out.push(make(s.role_key || "engineer", s.role_title || "New agent", p, s.model || "sonnet", s.effort));
    return { ok: true, members: out, index: out.length - 1 };
  };
  // remove i: its reports move up to i's parent. The lead cannot be removed.
  T.remove = function (ms, i) {
    if (ms[i].parent == null) return { ok: false, why: "The lead cannot be removed." };
    var up = ms[i].parent, out = [];
    ms.forEach(function (m, j) {
      if (j === i) return;
      var c = Object.assign({}, m), p = c.parent;
      if (p === i) p = up;
      if (p != null && p > i) p -= 1;
      c.parent = p; out.push(c);
    });
    return { ok: true, members: out };
  };

  // ---- levels: lead / managers / engineers
  T.LEVELS_DEFAULT = { leadModel: "opus", managers: 0, managerModel: "sonnet", engineers: 2, engineerModel: "sonnet" };
  T.size = function (c) { return 1 + c.managers + (c.managers > 0 ? c.managers * c.engineers : c.engineers); };
  T.fromLevels = function (c) {
    var ms = [make("lead", "Team lead", null, c.leadModel, "high")], n = 0;
    if (c.managers > 0) {
      for (var m = 1; m <= c.managers; m++) ms.push(make("manager", "Manager " + m, 0, c.managerModel, "high"));
      for (var m2 = 1; m2 <= c.managers; m2++) for (var e = 0; e < c.engineers; e++) { n += 1; ms.push(make("engineer", "Engineer " + n, m2, c.engineerModel, "high")); }
    } else {
      for (var e2 = 0; e2 < c.engineers; e2++) { n += 1; ms.push(make("engineer", "Engineer " + n, 0, c.engineerModel, "high")); }
    }
    return ms;
  };
  function sig(ms) {
    return T.dfs(ms).map(function (d) { var m = ms[d.i]; return [d.depth, m.role_title, m.role_key, m.model, m.effort].join("|"); }).join(";");
  }
  // the levels this tree is, or null when it was changed by hand (a rename, an extra report, another model for one person...)
  T.toLevels = function (ms) {
    var r = T.rootIndex(ms); if (r < 0) return null;
    if (ms.filter(function (m) { return m.parent == null; }).length !== 1) return null;
    var top = T.kids(ms, r), mg = top.filter(function (i) { return ms[i].role_key === "manager"; });
    var c = { leadModel: ms[r].model, managers: mg.length, managerModel: mg.length ? ms[mg[0]].model : T.LEVELS_DEFAULT.managerModel, engineers: 0, engineerModel: T.LEVELS_DEFAULT.engineerModel };
    var eng = mg.length ? T.kids(ms, mg[0]) : top;
    c.engineers = eng.length; if (eng.length) c.engineerModel = ms[eng[0]].model;
    return sig(T.fromLevels(c)) === sig(ms) ? c : null;
  };

  // ---- layout: a tidy tree from the parent links. Leaves take the next slot, a parent sits centred over its children.
  // opt: {w, h, gx, gy}. Returns {nodes: [{i, x, y, depth}], edges: [{from, to, d}], width, height}; i = index into ms.
  T.layout = function (ms, opt) {
    var o = Object.assign({ w: 150, h: 56, gx: 14, gy: 36 }, opt || {}), pos = {}, slot = 0, maxd = 0;
    if (!ms.length) return { nodes: [], edges: [], width: 0, height: 0 };
    (function place(i, d) {
      maxd = Math.max(maxd, d);
      var k = T.kids(ms, i), x;
      if (!k.length) { x = slot; slot += 1; }
      else { k.forEach(function (j) { place(j, d + 1); }); x = (pos[k[0]].x + pos[k[k.length - 1]].x) / 2; }
      pos[i] = { x: x, depth: d };
    })(T.rootIndex(ms), 0);
    var nodes = [], edges = [], step = o.w + o.gx;
    Object.keys(pos).forEach(function (s) {
      var i = Number(s), p = pos[i]; nodes.push({ i: i, x: Math.round(p.x * step), y: p.depth * (o.h + o.gy), depth: p.depth });
    });
    nodes.sort(function (a, b) { return a.i - b.i; });
    var at = {}; nodes.forEach(function (n) { at[n.i] = n; });
    nodes.forEach(function (n) {
      var p = ms[n.i].parent; if (p == null) return;
      var a = at[p], px = a.x + o.w / 2, py = a.y + o.h, cx = n.x + o.w / 2, cy = n.y, my = py + o.gy / 2;
      edges.push({ from: p, to: n.i, d: "M" + px + " " + py + "V" + my + "H" + cx + "V" + cy });
    });
    return { nodes: nodes, edges: edges, width: Math.max(slot, 1) * step - o.gx, height: (maxd + 1) * o.h + maxd * o.gy };
  };

  T.counts = function (ms) {
    var c = { total: ms.length, fable: 0, opus: 0, sonnet: 0, haiku: 0 };
    ms.forEach(function (m) { if (c[m.model] != null) c[m.model] += 1; });
    return c;
  };
  // the five fields the API takes, nothing else
  T.toApi = function (ms) {
    return ms.map(function (m) { return { role_key: m.role_key, role_title: m.role_title, parent: m.parent, model: m.model, effort: m.effort }; });
  };

  // ---- drawing (browser only): the boxes and connectors of layout(), scaled from the top-left corner.
  // box: container; ms: members; o: {size, scale, node(div, member, index)}. Returns {index: node div}.
  T.fitScale = function (L, w, h, min) {
    var k = 1; if (w > 0 && L.width > w) k = w / L.width; if (h > 0 && L.height > h) k = Math.min(k, h / L.height);
    return Math.max(min || 0.25, Math.min(1, Math.floor(k * 100) / 100));
  };
  T.draw = function (box, ms, o) {
    var d = root.document, NS = "http://www.w3.org/2000/svg", L = T.layout(ms, o.size), sc = o.scale || 1, nodes = {};
    function mk(cls) { var e = d.createElement("div"); e.className = cls; return e; }
    var outer = mk("tt-fit"), wrap = mk("tt");
    outer.style.width = Math.ceil(L.width * sc) + "px"; outer.style.height = Math.ceil(L.height * sc) + "px";
    wrap.style.width = L.width + "px"; wrap.style.height = L.height + "px"; if (sc !== 1) wrap.style.transform = "scale(" + sc + ")";
    var svg = d.createElementNS(NS, "svg"); svg.setAttribute("width", L.width); svg.setAttribute("height", L.height); svg.setAttribute("aria-hidden", "true");
    L.edges.forEach(function (e) { var p = d.createElementNS(NS, "path"); p.setAttribute("d", e.d); p.setAttribute("class", "tt-edge"); p.setAttribute("fill", "none"); svg.appendChild(p); });
    wrap.appendChild(svg);
    var w = (o.size && o.size.w) || 150, h = (o.size && o.size.h) || 56;
    L.nodes.forEach(function (n) {
      var m = ms[n.i], e = mk("tt-node m-" + m.model); e.style.left = n.x + "px"; e.style.top = n.y + "px"; e.style.width = w + "px"; e.style.height = h + "px";
      e.setAttribute("data-i", n.i); if (m.key) e.setAttribute("data-key", m.key); o.node(e, m, n.i); wrap.appendChild(e); nodes[n.i] = e;
    });
    outer.appendChild(wrap); box.replaceChildren(outer); return nodes;
  };

  root.TeamsTree = T;
  if (typeof module !== "undefined" && module.exports) module.exports = T;
})(typeof window !== "undefined" ? window : this);
