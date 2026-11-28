/* TASK-137: the pure parts of the Brain graph's label overlay, kept apart so they can be tested (tests/console/test_brain_viz_core.py runs
   them in a headless browser): projecting a world point with the camera's own matrices (and refusing points behind the camera or clipped by
   the near/far planes), a stable label priority order, and label culling with hysteresis + fading, so labels do not pop in and out while
   the camera moves. No DOM, no globals except the exported BrainVizCore. */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.BrainVizCore = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  /* Project a world point to screen pixels. `view` and `proj` are the camera's matrixWorldInverse and projectionMatrix (column-major
     16-element arrays, three.js Matrix4.elements), w/h the canvas size in CSS pixels. Returns null when the point is behind the camera
     (clip w <= 0, where a plain divide would MIRROR it onto the screen) or outside the near/far range; else {x, y, z (ndc depth), w}. */
  function projectPoint(view, proj, w, h, x, y, z) {
    var vx = view[0] * x + view[4] * y + view[8] * z + view[12];
    var vy = view[1] * x + view[5] * y + view[9] * z + view[13];
    var vz = view[2] * x + view[6] * y + view[10] * z + view[14];
    var cw = proj[3] * vx + proj[7] * vy + proj[11] * vz + proj[15];
    if (!(cw > 1e-6)) return null;
    var cx = proj[0] * vx + proj[4] * vy + proj[8] * vz + proj[12];
    var cy = proj[1] * vx + proj[5] * vy + proj[9] * vz + proj[13];
    var cz = proj[2] * vx + proj[6] * vy + proj[10] * vz + proj[14];
    var nz = cz / cw;
    if (nz < -1 || nz > 1) return null;
    return { x: (cx / cw + 1) * 0.5 * w, y: (1 - cy / cw) * 0.5 * h, z: nz, w: cw };
  }

  /* Screen pixels per world unit at clip depth cw (perspective): proj[5] is 1/tan(fov/2). */
  function pxPerUnit(proj, h, cw) { return (proj[5] * h * 0.5) / cw; }

  /* How much the camera moved between two frames: the summed absolute change of its view matrix elements. */
  function cameraDelta(a, b) {
    if (!a || !b) return 0;
    var s = 0;
    for (var i = 0; i < 16; i++) s += Math.abs(a[i] - b[i]);
    return s;
  }

  var RANK = { root: 0, domain: 1, subdomain: 2, concept: 3, note: 4 };
  /* Label priority: root, domain hub, subdomain hub, concept hub, then notes by degree; ties break on id, so the order never depends on
     the order the nodes happen to be in (the same set always yields the same winners). */
  function priority(c) {
    var r = RANK[c.level]; if (r == null) r = 4;
    return r;
  }
  function order(cands) {
    return cands.slice().sort(function (a, b) {
      var pa = priority(a), pb = priority(b);
      if (pa !== pb) return pa - pb;
      if ((b.deg || 0) !== (a.deg || 0)) return (b.deg || 0) - (a.deg || 0);
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
  }

  function overlaps(a, b) { return a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y; }
  function grow(r, k) { return { x: r.x - k, y: r.y - k, w: r.w + 2 * k, h: r.h + 2 * k }; }

  /* Label culling with hysteresis and fading. Keep ONE instance per overlay and call update() every frame with this frame's candidates
     ({id, level, deg, rect:{x,y,w,h}}). A label that was visible last frame survives a marginal overlap (its box is shrunk before the
     test); a new one needs clear space (its box is grown); both rules mean a label never flickers because a neighbour moved a pixel.
     Visibility is a fade (alpha moves toward 0 or 1 at 1/fadeMs per ms). While the camera moves fast (opts.fast) only hubs
     (levels root..subdomain) are candidates, and notes' labels fade out. Returns [{id, alpha, rect}] for everything still visible. */
  function LabelFader(opts) {
    opts = opts || {};
    var fadeMs = opts.fadeMs || 150, shrink = opts.shrink == null ? 0.22 : opts.shrink, margin = opts.margin == null ? 4 : opts.margin;
    var state = {}, lastT = null;
    this.state = state;
    this.update = function (cands, now, flags) {
      flags = flags || {};
      var dt = lastT == null ? fadeMs : Math.max(0, Math.min(250, now - lastT)); lastT = now;
      var step = dt / fadeMs, accepted = [], want = {}, i, c;
      var list = order(cands);
      for (i = 0; i < list.length; i++) {
        c = list[i];
        if (flags.fast && priority(c) > RANK.subdomain) continue;      // fast camera motion: hub labels only
        var st = state[c.id], was = !!(st && st.alpha > 0.05), r = c.rect, test = was ? grow(r, -Math.min(r.w, r.h) * shrink) : grow(r, margin), blocked = false;
        for (var j = 0; j < accepted.length; j++) {
          var other = accepted[j].was ? grow(accepted[j].rect, -Math.min(accepted[j].rect.w, accepted[j].rect.h) * shrink) : accepted[j].rect;
          if (overlaps(test, other)) { blocked = true; break; }
        }
        if (!blocked) { accepted.push({ id: c.id, rect: r, was: was }); want[c.id] = c; }
      }
      var out = [];
      Object.keys(state).forEach(function (id) { if (!want[id]) { state[id].alpha -= step; if (state[id].alpha <= 0.01) delete state[id]; } });
      accepted.forEach(function (a) {
        var st = state[a.id] || (state[a.id] = { alpha: 0 });
        st.alpha = Math.min(1, st.alpha + step); st.rect = a.rect;
      });
      Object.keys(state).forEach(function (id) { out.push({ id: id, alpha: state[id].alpha, rect: state[id].rect }); });
      return out;
    };
  }

  /* TASK-138: focus and panning math. bounds(points) = the bounding-box centre and the radius of the smallest sphere around it that holds
     every point. fitDistance = how far a perspective camera must stand from that sphere to see all of it (the tighter of the vertical and
     horizontal fields of view). fitScale2d = the 2D zoom that fits it. defaultDirection = the camera's default orbit angle, as a unit vector
     from the focus point to the camera. worldPerPixel = world units per screen pixel at the focus distance (pan the camera and its target by
     dx * this and the point under the cursor stays under the cursor). */
  function bounds(points) {
    if (!points || !points.length) return null;
    var minx = Infinity, miny = Infinity, minz = Infinity, maxx = -Infinity, maxy = -Infinity, maxz = -Infinity, i, p;
    for (i = 0; i < points.length; i++) {
      p = points[i]; var z = p.z || 0;
      if (p.x < minx) minx = p.x; if (p.x > maxx) maxx = p.x; if (p.y < miny) miny = p.y; if (p.y > maxy) maxy = p.y; if (z < minz) minz = z; if (z > maxz) maxz = z;
    }
    var cx = (minx + maxx) / 2, cy = (miny + maxy) / 2, cz = (minz + maxz) / 2, r = 0;
    for (i = 0; i < points.length; i++) { p = points[i]; r = Math.max(r, Math.hypot(p.x - cx, p.y - cy, (p.z || 0) - cz)); }
    return { cx: cx, cy: cy, cz: cz, radius: r };
  }
  function radiusAround(points, cx, cy, cz) {
    var r = 0; for (var i = 0; i < points.length; i++) r = Math.max(r, Math.hypot(points[i].x - cx, points[i].y - cy, (points[i].z || 0) - cz)); return r;
  }
  function fitDistance(radius, fovDeg, aspect, pad) {
    var half = (fovDeg * Math.PI) / 360, t = Math.min(Math.tan(half), Math.tan(half) * (aspect || 1));
    return (Math.max(radius, 1) * (pad || 1.12)) / Math.sin(Math.atan(t));
  }
  function fitScale2d(radius, w, h, padPx) { return Math.max(0.02, (Math.min(w, h) / 2 - (padPx || 0)) / Math.max(radius, 1)); }
  function defaultDirection() { var x = 0.32, y = 0.22, z = 1, n = Math.hypot(x, y, z); return { x: x / n, y: y / n, z: z / n }; }
  /* How far to move the camera AND its target for a drag of (dx, dy) screen pixels: against the drag along the camera's screen-right axis
     and with it along screen-up (dy grows downward), scaled by worldPerPixel, so the point under the cursor follows the cursor. `right` and
     `up` are the camera's world-space axes (matrixWorld columns 0 and 1). */
  function panDelta(dx, dy, right, up, k) {
    return [(-dx * right[0] + dy * up[0]) * k, (-dx * right[1] + dy * up[1]) * k, (-dx * right[2] + dy * up[2]) * k];
  }
  function worldPerPixel(dist, fovDeg, heightPx) { return (2 * dist * Math.tan((fovDeg * Math.PI) / 360)) / heightPx; }
  /* What the Space key does. ev: {over: the pointer is over the graph, typing: focus is in a text field, repeat, mode: "3d"|"2d", mods: ctrl/meta/alt}.
     "press" = start pan mode (and swallow the key), "swallow" = key repeat while panning (swallow it, change nothing), "ignore" = leave the
     key alone (typing, pointer elsewhere, 2D, or a modifier combination), so the page still scrolls and the composer still gets spaces. */
  function spaceAction(ev) {
    if (!ev || ev.typing || !ev.over || ev.mode !== "3d" || ev.mods) return "ignore";
    return ev.repeat ? "swallow" : "press";
  }
  function isTypingTarget(tag, editable) { tag = String(tag || "").toUpperCase(); return !!editable || tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT"; }

  /* The 2D view's rotation (screen y grows downward, so a positive angle looks clockwise). sweep = the signed angle, in (-PI, PI],
     from (ax, ay) to (bx, by) as seen from (cx, cy). The view's turn is ONE rigid transform {a, tx, ty} (shown = R(a) * original + t):
     turning about any point composes into it, so the original layout can always be got back exactly. */
  function sweep(cx, cy, ax, ay, bx, by) {
    var d = Math.atan2(by - cy, bx - cx) - Math.atan2(ay - cy, ax - cx);
    while (d > Math.PI) d -= 2 * Math.PI;
    while (d <= -Math.PI) d += 2 * Math.PI;
    return d;
  }
  function turn(x, y, a) { var c = Math.cos(a), s = Math.sin(a); return { x: c * x - s * y, y: s * x + c * y }; }
  function applyRigid(r, x, y) { var p = turn(x, y, r.a); return { x: p.x + r.tx, y: p.y + r.ty }; }
  function unRigid(r, x, y) { return turn(x - r.tx, y - r.ty, -r.a); }
  function turnAbout(r, ox, oy, d) { var t = turn(r.tx - ox, r.ty - oy, d); return { a: r.a + d, tx: ox + t.x, ty: oy + t.y }; }
  function rotateNodes(nodes, ox, oy, d) {   // positions, pins and velocities, about (ox, oy)
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i], p;
      if (n.x != null && n.y != null) { p = turn(n.x - ox, n.y - oy, d); n.x = ox + p.x; n.y = oy + p.y; }
      if (n.fx != null && n.fy != null) { p = turn(n.fx - ox, n.fy - oy, d); n.fx = ox + p.x; n.fy = oy + p.y; }
      if (n.vx != null && n.vy != null) { p = turn(n.vx, n.vy, d); n.vx = p.x; n.vy = p.y; }
    }
  }
  /* Turn what is on screen: the nodes and the view's centre go round graph (0,0) by the same angle, so the picture turns about the
     middle of the screen while the forces, which pull toward (0,0), see the same layout and do not slide it on the next reheat. */
  function turnPicture(nodes, r, centre, d) { rotateNodes(nodes, 0, 0, d); return { rot: turnAbout(r, 0, 0, d), centre: turn(centre.x, centre.y, d) }; }
  function hitNode(nodes, x, y, radius, slack) {   // the nearest node whose disc (plus slack) holds the point, else null
    var best = null, near = Infinity;
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i]; if (n.x == null) continue;
      var d = Math.hypot(n.x - x, n.y - y);
      if (d <= radius(n) + (slack || 0) && d < near) { near = d; best = n; }
    }
    return best;
  }
  /* A wheel event that is a trackpad's two-finger drag (pan) rather than a zoom: it moves sideways, or it follows such a move at once
     (the same gesture). A pinch arrives with ctrlKey and zooms; a mouse wheel is vertical only and zooms. */
  function wheelIsPan(e, lastPanAt, now) {
    if (!e || e.ctrlKey || e.metaKey) return false;
    return !!e.deltaX || now - lastPanAt < 200;
  }

  return { sweep: sweep, applyRigid: applyRigid, unRigid: unRigid, turnAbout: turnAbout, rotateNodes: rotateNodes, turnPicture: turnPicture, hitNode: hitNode, wheelIsPan: wheelIsPan, bounds: bounds, radiusAround: radiusAround, fitDistance: fitDistance, fitScale2d: fitScale2d, defaultDirection: defaultDirection, worldPerPixel: worldPerPixel, panDelta: panDelta, spaceAction: spaceAction, isTypingTarget: isTypingTarget, projectPoint: projectPoint, pxPerUnit: pxPerUnit, cameraDelta: cameraDelta, order: order, priority: priority, LabelFader: LabelFader, overlaps: overlaps };
});
