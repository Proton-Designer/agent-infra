// Run in a console page: every stack of like rows, padded to 60 in the browser, and whether something round it then scrolls
// (tests/console/test_lists_capped.py). A new list that can grow gets `.n-scroll` or `.h-scroll`.
(() => {
  const SKIP = new Set(['SPAN','STRONG','SMALL','B','I','EM','P','H1','H2','H3','H4','H5','BR','OPTION','INPUT','SVG','PATH','DT','DD','SCRIPT','TEMPLATE','STYLE','LINK','META','CODE']);
  const name = e => e.tagName.toLowerCase() + (e.id ? '#' + e.id.replace(/[0-9A-Z]{10,}|\d+/g, '*') : '') + (typeof e.className === 'string' && e.className ? '.' + e.className.trim().split(/\s+/).slice(0, 2).join('.') : '') + (e.dataset && e.dataset.qa ? '[' + e.dataset.qa + ']' : '');
  const out = [];
  const all = [...document.querySelectorAll('body *')];
  for (const p of all) {
    if (!p.isConnected || !p.checkVisibility() || p.closest('nav,header,select,svg,[data-qa=statusbar]')) continue;
    const groups = {};
    for (const c of p.children) {
      if (SKIP.has(c.tagName.toUpperCase()) || !c.checkVisibility() || !c.getClientRects().length) continue;
      (groups[c.tagName + '.' + ((c.className + '').trim().split(/\s+/)[0] || '')] ||= []).push(c);
    }
    for (const g of Object.values(groups)) {
      if (g.length < 2) continue;
      const a = g[0].getBoundingClientRect(), b = g[1].getBoundingClientRect();
      if (!(b.top >= a.bottom - 2 && Math.abs(a.left - b.left) < 6 && a.height > 14)) continue;
      const added = [];
      const last = g[g.length - 1];
      for (let i = g.length; i < 60; i++) { const n = last.cloneNode(true); n.querySelectorAll('[id]').forEach(x => x.removeAttribute('id')); n.removeAttribute('id'); last.after(n); added.push(n); }
      let capped = false;
      for (let n = p; n && n !== document.body && n.tagName !== 'MAIN' && n !== document.documentElement; n = n.parentElement) {
        const o = getComputedStyle(n).overflowY;
        if ((o === 'auto' || o === 'scroll') && n.scrollHeight > n.clientHeight + 4 && n.clientHeight <= innerHeight * 0.92) { capped = name(n) + ' ' + n.clientHeight; break; }
      }
      added.forEach(n => n.remove());
      out.push({list: name(p), row: name(g[0]), n: g.length, capped});
    }
  }
  return JSON.stringify(out);
})()
