/* How the three pages were measured: node measure.js [folder for pictures]. Needs Playwright with Chromium. Serves this folder the way the hub
   does (its Content-Security-Policy, gzip), opens each page with 7 and 40 items, wide and phone, and prints sizes, pictures per second and errors. */
const { chromium } = require("playwright"), http = require("http"), fs = require("fs"), path = require("path"), zlib = require("zlib"), out = process.argv[2];
const TYPE = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css" }, CSP = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'";
const server = http.createServer((q, s) => {
  const f = path.join(__dirname, path.normalize(new URL(q.url, "http://x").pathname));
  if (!fs.existsSync(f) || !fs.statSync(f).isFile()) { s.writeHead(404); return s.end(); }
  s.writeHead(200, { "Content-Type": TYPE[path.extname(f)] || "text/plain", "Content-Security-Policy": CSP, "Content-Encoding": "gzip" }); s.end(zlib.gzipSync(fs.readFileSync(f)));
}).listen(0, "127.0.0.1", async () => {
  const home = "http://127.0.0.1:" + server.address().port + "/", b = await chromium.launch({ args: ["--enable-unsafe-swiftshader"] });
  for (const page of ["front", "town", "stream"]) for (const [name, n, w, h, still] of [["wide", 7, 1280, 800], ["wide", 40, 1280, 800], ["reduced motion", 40, 1280, 800, 1], ["phone", 7, 390, 844], ["phone", 40, 390, 844]]) {
    const c = await b.newContext({ viewport: { width: w, height: h }, isMobile: w < 700, hasTouch: w < 700, reducedMotion: still ? "reduce" : "no-preference" }), p = await c.newPage(), wrong = []; let bytes = 0;
    p.on("console", m => { if (m.type() === "error") wrong.push(m.text()); }); p.on("pageerror", e => wrong.push(String(e)));
    const cdp = await c.newCDPSession(p); await cdp.send("Network.enable"); await cdp.send("Performance.enable"); cdp.on("Network.loadingFinished", e => { bytes += e.encodedDataLength; });
    await p.goto(home + page + ".html?theme=light&n=" + n); await p.waitForTimeout(2800);
    const busy = async () => (await cdp.send("Performance.getMetrics")).metrics.find(m => m.name === "TaskDuration").value, count = () => p.evaluate(() => K.frames), rate = async () => { const a = await count(), t = Date.now(); await p.waitForTimeout(1500); return ((await count()) - a) / (Date.now() - t) * 1000; };
    const t0 = await busy(), idle = await rate(), load = (await busy() - t0) / 1.5 * 100; let turning = "";
    if (page === "town" && w > 700 && !still) { let on = true; await p.mouse.move(400, 720); await p.mouse.down(); const drag = (async () => { for (let i = 0; on; i++) await p.mouse.move(400 + i % 200, 720); })(); turning = " turning " + (await rate()).toFixed(0) + "/s"; on = false; await drag; await p.mouse.up(); await p.waitForTimeout(1200); }
    console.log(page.padEnd(7), (name + ", " + n).padEnd(19), (bytes / 1000).toFixed(0).padStart(4) + " KB", " idle " + idle.toFixed(0) + "/s" + turning, " script and layout " + load.toFixed(1) + "%", " too wide by " + await p.evaluate(() => document.documentElement.scrollWidth - innerWidth), wrong.length ? "ERRORS " + wrong.join(" | ") : "no errors");
    if (out && !still) await p.screenshot({ path: path.join(out, `${page}-${w}-${n}.png`) }); await c.close();
  }
  await b.close(); server.close();
});
