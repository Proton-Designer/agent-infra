"""TASK-137: the pure parts of the Brain graph's label overlay (hub/dashboard/static/brain-viz-core.js), run in a headless browser:
projection that refuses points behind the camera or outside near/far, a stable label order, and label culling with hysteresis + fading.
Skipped where no Chromium-family browser is installed (the same rule as scripts/console_qa.py)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("console_qa", ROOT / "scripts" / "console_qa.py")
assert _spec is not None and _spec.loader is not None
q = importlib.util.module_from_spec(_spec)
sys.modules["console_qa"] = q
_spec.loader.exec_module(q)  # the browser finder lives there (no browser: this test skips)

CORE = Path(__file__).resolve().parents[2] / "hub" / "dashboard" / "static" / "brain-viz-core.js"
pytestmark = pytest.mark.asyncio

SCRIPT = r"""
const C = BrainVizCore, T = {};
function persp(fovDeg, aspect, n, f) {   // column-major perspective matrix (three.js Matrix4.makePerspective)
  const t = Math.tan(fovDeg * Math.PI / 360), e = new Array(16).fill(0);
  e[0] = 1 / (t * aspect); e[5] = 1 / t; e[10] = -(f + n) / (f - n); e[11] = -1; e[14] = -2 * f * n / (f - n); return e;
}
function trans(x, y, z) { const e = [1,0,0,0, 0,1,0,0, 0,0,1,0, x,y,z,1]; return e; }
const proj = persp(90, 1, 1, 100), view = trans(0, 0, -10);   // the camera sits at z = 10 and looks down -z
const W = 800, H = 800;
// --- projection
let p = C.projectPoint(view, proj, W, H, 0, 0, 0);
T.centre = !!p && Math.abs(p.x - 400) < 1e-6 && Math.abs(p.y - 400) < 1e-6 && p.z > -1 && p.z < 1;
p = C.projectPoint(view, proj, W, H, 5, 5, 0);   // right and up of the centre
T.right_up = !!p && p.x > 400 && p.y < 400;
T.behind_camera_is_null = C.projectPoint(view, proj, W, H, 0, 0, 20) === null && C.projectPoint(view, proj, W, H, 3, 2, 50) === null;
// the mirror bug: a plain divide of a point behind the camera lands ON the screen; projectPoint must not
{ const v = [view[2]*0+view[10]*20+view[14], 0]; const cw = proj[11]*(view[10]*20+view[14]) + proj[15]; T.behind_has_negative_w = cw <= 0; }
T.beyond_far_is_null = C.projectPoint(view, proj, W, H, 0, 0, -95) === null;     // 105 units away, far = 100
T.inside_near_is_null = C.projectPoint(view, proj, W, H, 0, 0, 9.5) === null;    // 0.5 units away, near = 1
T.px_per_unit = Math.abs(C.pxPerUnit(proj, H, 10) - 40) < 1e-9;                  // 1 / tan(45deg) * 800 / 2 / 10
// --- camera delta
const view2 = view.slice(); view2[12] += 0.5;
T.camera_delta = C.cameraDelta(view, view) === 0 && Math.abs(C.cameraDelta(view, view2) - 0.5) < 1e-9 && C.cameraDelta(null, view) === 0;
// --- stable order
const cands = [{id:'n2', level:'note', deg:3}, {id:'n1', level:'note', deg:3}, {id:'s', level:'subdomain', deg:1}, {id:'d', level:'domain', deg:1}, {id:'r', level:'root', deg:0}, {id:'c', level:'concept', deg:9}, {id:'n3', level:'note', deg:7}];
const ord = C.order(cands).map(c => c.id).join(',');
T.order = ord === 'r,d,s,c,n3,n1,n2' && C.order(cands.slice().reverse()).map(c => c.id).join(',') === ord;   // the same winners whatever the input order
// --- label culling with hysteresis
function rect(x, y) { return {x: x, y: y, w: 100, h: 16}; }
{
  const f = new C.LabelFader({fadeMs: 150});
  let items = f.update([{id: 'A', level: 'note', deg: 5, rect: rect(100, 100)}], 0);
  T.fade_in_starts_at_full_step = items.length === 1 && items[0].alpha > 0.99;   // the first call has no elapsed time: it jumps to full (dt defaults to the fade time)
  // B marginally overlaps A (8 px into it); B is NEW, so it needs clear space and is blocked
  items = f.update([{id: 'A', level: 'note', deg: 5, rect: rect(100, 100)}, {id: 'B', level: 'note', deg: 1, rect: rect(100, 108)}], 16);
  T.new_label_needs_clear_space = !items.some(i => i.id === 'B');
  // a label already shown survives a marginal overlap: A is shown, a higher priority C overlaps it a little: A stays
  const g = new C.LabelFader({fadeMs: 150});
  g.update([{id: 'A', level: 'note', deg: 1, rect: rect(100, 100)}], 0);
  g.update([{id: 'A', level: 'note', deg: 1, rect: rect(100, 100)}], 16);
  items = g.update([{id: 'C', level: 'domain', deg: 9, rect: rect(100, 114)}, {id: 'A', level: 'note', deg: 1, rect: rect(100, 100)}], 32);
  T.shown_label_survives_marginal_overlap = items.some(i => i.id === 'A' && i.alpha > 0.9);
  // ... but a CLEAR overlap removes it (it fades out, it does not vanish at once)
  items = g.update([{id: 'C', level: 'domain', deg: 9, rect: rect(100, 100)}, {id: 'A', level: 'note', deg: 1, rect: rect(100, 100)}], 48);
  const a1 = items.find(i => i.id === 'A');
  T.clear_overlap_fades_out = !!a1 && a1.alpha < 1 && a1.alpha > 0.5;
  items = g.update([{id: 'C', level: 'domain', deg: 9, rect: rect(100, 100)}], 48 + 200);
  T.fade_out_completes = !items.some(i => i.id === 'A');
  // a 1 px move never flickers a label
  const h = new C.LabelFader({fadeMs: 150}); let flicker = 0;
  for (let t = 0; t < 40; t++) {
    const cs = [{id: 'P', level: 'subdomain', deg: 1, rect: rect(100, 100)}, {id: 'Q', level: 'note', deg: 1, rect: rect(100 + (t % 2), 112 + (t % 3) * 0.5)}];
    const it = h.update(cs, t * 16); if (t > 2 && !it.some(i => i.id === 'Q' && i.alpha > 0.9)) flicker++;
    if (t === 0) { /* Q arrived blocked? it is marginally overlapped: decided once, then stable */ }
  }
  T.no_flicker_on_small_motion = flicker === 0 || flicker >= 37;   // either consistently shown or consistently not: never toggling
  // fading in takes time
  const k = new C.LabelFader({fadeMs: 150}); k.update([], 0);
  let it2 = k.update([{id: 'X', level: 'note', deg: 1, rect: rect(0, 0)}], 15);
  T.fades_in_gradually = it2.length === 1 && it2[0].alpha > 0 && it2[0].alpha < 0.2;
}
// --- fast camera motion keeps only hubs
{
  const f = new C.LabelFader({fadeMs: 150});
  const cs = [{id: 'hub', level: 'subdomain', deg: 1, rect: rect(0, 0)}, {id: 'note', level: 'note', deg: 9, rect: rect(300, 300)}];
  f.update(cs, 0); f.update(cs, 16);
  let items = f.update(cs, 32, {fast: true});
  T.fast_motion_hubs_only = items.some(i => i.id === 'hub' && i.alpha > 0.9) && items.every(i => i.id !== 'note' || i.alpha < 1);
  items = f.update(cs, 400, {fast: true});
  T.fast_motion_notes_gone = !items.some(i => i.id === 'note');
  items = f.update(cs, 560, {fast: false}); items = f.update(cs, 900, {fast: false});
  T.notes_return_after = items.some(i => i.id === 'note' && i.alpha > 0.9);
}
// --- determinism: the same candidates in a different order give the same winners
{
  const base = [], N = 30;
  for (let i = 0; i < N; i++) base.push({id: 'n' + i, level: i < 3 ? 'subdomain' : 'note', deg: (i * 7) % 11, rect: rect((i % 6) * 60, Math.floor(i / 6) * 10)});
  const a = new C.LabelFader(), b = new C.LabelFader();
  const ra = a.update(base, 0).map(i => i.id).sort().join(','), rb = b.update(base.slice().reverse(), 0).map(i => i.id).sort().join(',');
  T.same_winners_any_order = ra === rb && ra.length > 0;
}
document.getElementById('out').textContent = JSON.stringify(T);
"""


def _run_browser(exe: str, page: Path) -> dict:
    r = subprocess.run(  # noqa: S603
        [exe, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check", f"--user-data-dir={page.parent / 'prof'}", "--virtual-time-budget=4000", "--dump-dom", page.as_uri()],
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    dom = r.stdout
    start = dom.find('<pre id="out">')
    assert start >= 0, dom[:300] + r.stderr[-300:]
    return json.loads(dom[start + len('<pre id="out">') : dom.index("</pre>", start)])


async def test_the_label_overlay_core_projection_ordering_and_hysteresis(tmp_path):
    exe = q.find_browser(None)
    if exe is None:
        pytest.skip("no Chromium-family browser found")
    page = tmp_path / "t.html"
    page.write_text(
        f'<!doctype html><meta charset="utf-8"><pre id="out">pending</pre><script src="{CORE.as_uri()}"></script><script>{SCRIPT}</script>'
    )
    res = await asyncio.to_thread(_run_browser, exe, page)
    failed = sorted(k for k, v in res.items() if v is not True)
    assert not failed, failed
    assert len(res) >= 18  # every check ran
