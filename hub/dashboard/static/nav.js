/* CONSOLE-TAB-INSTANT: a tap on a tab swaps the page's content, not the page. The shell (menus, header, scripts, styles) stays;
   the tapped tab lights up on pointerdown and the page is asked for right then. A screen's own scripts run again on every visit,
   and everything they registered (page-wide listeners, timers, live streams, observers) is taken away when the screen is left.
   Anything unexpected (a login page, a new release, an error) falls back to an ordinary full load. Loaded FIRST of the body
   scripts: live streams must be seen from the start. */
(function () {
  "use strict";
  var doc = document, win = window;
  if (!win.fetch || !win.history || !history.pushState || !win.DOMParser) return;
  var NativeES = win.EventSource, nativeInterval = win.setInterval, nativeClear = win.clearInterval, nativeFrame = win.requestAnimationFrame;

  // ---------------------------------------------------------------- what a screen owns
  function record() { return { live: true, undo: [], wrapped: new Map() }; }  // wrapped: the screen's own function -> what was really added
  var screen = record(), running = null;
  function fromScreenScript() {  // a script that stands after the marker is the page's own, not the shell's
    var s = doc.currentScript, mark = doc.getElementById("screen-scripts");
    return !!(s && mark && (mark.compareDocumentPosition(s) & Node.DOCUMENT_POSITION_FOLLOWING));
  }
  function owner() { return running || (fromScreenScript() ? screen : null); }
  function within(own, fn) {
    return function () {
      if (!own.live) return;
      var before = running; running = own;
      try { return typeof fn === "function" ? fn.apply(this, arguments) : fn.handleEvent.apply(fn, arguments); } finally { running = before; }
    };
  }
  var targets = 0;
  function scoped(target) {
    var add = target.addEventListener, remove = target.removeEventListener, nth = ++targets;
    function key(type, opts) { return nth + " " + type + " " + !!(opts && (opts === true || opts.capture)); }
    target.addEventListener = function (type, fn, opts) {
      var own = owner();
      if (!own || !fn) return add.call(target, type, fn, opts);
      var mine = own.wrapped.get(fn) || {}, k = key(type, opts);
      var w = mine[k] || (mine[k] = within(own, fn));  // the same one again: added twice is still added once
      own.wrapped.set(fn, mine);
      add.call(target, type, w, opts);
      own.undo.push(function () { remove.call(target, type, w, opts); });
    };
    target.removeEventListener = function (type, fn, opts) {  // a screen takes its own listener back by its own function
      var k = key(type, opts), found = [running, screen].map(function (own) { var m = own && own.wrapped.get(fn); return m && m[k]; });
      return remove.call(target, type, found[0] || found[1] || fn, opts);
    };
  }
  [win, doc, doc.body, doc.documentElement].forEach(scoped);
  win.setInterval = function (fn, ms) {
    var own = owner();
    if (!own || typeof fn !== "function") return nativeInterval.apply(win, arguments);
    var id = nativeInterval.call(win, within(own, fn), ms);
    own.undo.push(function () { nativeClear.call(win, id); });
    return id;
  };
  win.requestAnimationFrame = function (fn) {
    var own = owner();
    return nativeFrame.call(win, own ? within(own, fn) : fn);
  };
  if (NativeES) {  // every live stream opened from here on belongs to the screen showing: it is closed when that screen is left
    var Stream = function (url, init) {
      var es = new NativeES(url, init);
      screen.undo.push(function () { es.close(); });
      return es;
    };
    Stream.CONNECTING = 0; Stream.OPEN = 1; Stream.CLOSED = 2; Stream.prototype = NativeES.prototype;
    win.EventSource = Stream;
  }
  ["MutationObserver", "ResizeObserver", "IntersectionObserver"].forEach(function (name) {
    var Native = win[name];
    if (!Native) return;
    var Observer = function (fn, opts) {
      var own = owner(), seen = new Native(own ? within(own, fn) : fn, opts);
      if (own) own.undo.push(function () { seen.disconnect(); });
      return seen;
    };
    Observer.prototype = Native.prototype;
    win[name] = Observer;
  });

  var atBoot = Array.prototype.slice.call(doc.body.children);
  function leave() {
    doc.dispatchEvent(new CustomEvent("hub:leave"));
    screen.live = false;
    screen.undo.splice(0).forEach(function (undo) { try { undo(); } catch (e) {} });
    screen = record();
    // menus, dialogs and notes the screen hung on <body>
    Array.prototype.slice.call(doc.body.children).forEach(function (el) {
      if (atBoot.indexOf(el) < 0 && el.tagName !== "SCRIPT" && el.tagName !== "TEMPLATE") el.remove();
    });
    doc.body.classList.remove("sheet-open");
    var open = doc.querySelector("dialog.palette[open]"); if (open) open.close();
  }

  // ---------------------------------------------------------------- asking for a page
  var FRESH_MS = 5000, GIVE_UP_MS = 8000, ahead = null;
  function ask(url) {
    var stop = win.AbortController ? new AbortController() : null;
    var timer = stop && setTimeout(function () { stop.abort(); }, GIVE_UP_MS);
    return fetch(url, { credentials: "same-origin", headers: { Accept: "text/html" }, signal: stop ? stop.signal : undefined }).then(function (r) {
      return r.text().then(function (text) { if (timer) clearTimeout(timer); return { ok: r.ok, url: r.url, text: text }; });
    });
  }
  function prefetch(url) {
    if (ahead && ahead.url === url && Date.now() - ahead.at < FRESH_MS) return;
    ahead = { url: url, at: Date.now(), page: ask(url) };
    ahead.page.catch(function () {});
  }
  function take(url) {  // used once: what a screen shows is never older than the tap that opened it
    var got = ahead && ahead.url === url && Date.now() - ahead.at < FRESH_MS ? ahead.page : ask(url);
    ahead = null;
    return got;
  }

  // ---------------------------------------------------------------- putting it on screen
  function $$(s, c) { return Array.prototype.slice.call((c || doc).querySelectorAll(s)); }
  function between(root, from, to) {
    var out = [], el = root.querySelector(from);
    for (el = el && el.nextElementSibling; el && !el.matches(to); el = el.nextElementSibling) out.push(el);
    return out;
  }
  function shellOf(root) {  // the release the page was made with: a different one needs a full load
    return $$('script[src*="/nav.js"], link[href*="/os.css"], script[src*="/os.js"]', root).map(function (e) { return e.getAttribute("src") || e.getAttribute("href"); }).join(" ");
  }
  var shell = null;
  function styles(next) {  // the new screen's stylesheets, loaded but not yet applying
    return Promise.all(between(next, 'meta[name="screen-styles"]', 'meta[name="screen-styles-end"]').map(function (link) {
      return new Promise(function (done) {
        var el = doc.createElement("link");
        el.rel = "stylesheet"; el.media = "not all"; el.href = link.getAttribute("href");
        el.onload = el.onerror = function () { done(el); };
        var end = doc.querySelector('meta[name="screen-styles-end"]');
        end.parentNode.insertBefore(el, end);
      });
    }));
  }
  function copyLinks(next, sel) {  // badges and the highlighted tab, as the server drew them
    var now = $$(sel), then = $$(sel, next);
    if (now.length !== then.length) return;
    now.forEach(function (a, i) {
      a.className = then[i].className;
      if (then[i].hasAttribute("aria-current")) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
      if (a.innerHTML !== then[i].innerHTML) a.innerHTML = then[i].innerHTML;
    });
  }
  function header(next) {
    var h1 = doc.querySelector(".top h1"), th = next.querySelector(".top h1");
    if (h1 && th) h1.textContent = th.textContent;
    doc.title = next.title;
    ["#statusbar", ".mode-host"].forEach(function (sel) {
      var a = doc.querySelector(sel), b = next.querySelector(sel);
      if (!a || !b || !b.firstElementChild || a.querySelector("details[open]") || a.innerHTML === b.innerHTML) return;
      a.innerHTML = b.innerHTML; if (win.htmx) win.htmx.process(a);
    });
    var ta = doc.querySelector(".top-ask"), tb = next.querySelector(".top-ask");  // NEW-HOME: Home's ask bar lives in the header
    var kept = ta && tb && ta.querySelector("form") && tb.firstElementChild;  // one bar: what is typed in it stays
    if (ta && tb && !kept && win.htmx && (ta.firstElementChild || tb.firstElementChild)) win.htmx.swap(ta, tb.innerHTML, { swapStyle: "innerHTML", swapDelay: 0, settleDelay: 0 });
    var cur = doc.querySelector(".top-reply"), want = next.querySelector(".top-reply");  // Home has its own place for the answer
    if (cur && !want) cur.remove();
    else if (want && !cur) { var box = doc.importNode(want, true); doc.querySelector(".top").after(box); if (win.htmx) win.htmx.process(box); }
    [".side .nav a", ".tabbar a, .tabbar button"].forEach(function (sel) { copyLinks(next, sel); });
  }
  var loadedOnce = {}, ready = Promise.resolve();
  function scripts(next) {  // in document order; a vendored library is loaded once and kept. `ready`: they have all run (a screen is not left before)
    var mark = doc.getElementById("screen-scripts");
    $$("script[src]", doc.body).forEach(function (s) {
      if (!(mark.compareDocumentPosition(s) & Node.DOCUMENT_POSITION_FOLLOWING)) return;
      if (s.getAttribute("src").indexOf("/vendor/") >= 0) loadedOnce[s.getAttribute("src")] = true; else s.remove();
    });
    ready = Promise.all(between(next, "#screen-scripts", "never").map(function (s) {
      var src = s.tagName === "SCRIPT" && s.getAttribute("src");
      if (!src || loadedOnce[src]) return null;
      return new Promise(function (done) {
        var el = doc.createElement("script");
        el.src = src; el.async = false; el.onload = el.onerror = done;
        doc.body.appendChild(el);
      });
    }));
  }
  function show(next, sheets) {
    var main = doc.querySelector("main.page"), to = next.querySelector("main.page");
    var old = between(doc, 'meta[name="screen-styles"]', 'meta[name="screen-styles-end"]').filter(function (el) { return sheets.indexOf(el) < 0; });
    leave();
    sheets.forEach(function (el) { el.media = "all"; });
    old.forEach(function (el) { el.remove(); });
    header(next);
    main.className = to.className;
    // As on a full load, the screen's scripts run BEFORE htmx takes up the new content (its first requests may carry what a
    // script just added, e.g. a remembered filter): hx-disable holds htmx off until they have.
    main.setAttribute("hx-disable", "");
    win.htmx.swap(main, to.innerHTML, { swapStyle: "innerHTML", swapDelay: 0, settleDelay: 0 });
    doc.dispatchEvent(new CustomEvent("hub:enter"));
    var shown = screen;
    scripts(next);
    ready = ready.then(function () {
      if (shown !== screen) return;
      main.removeAttribute("hx-disable");
      win.htmx.process(main);
    });
  }

  // ---------------------------------------------------------------- going there
  var seq = 0, here = location.pathname + location.search;
  function full(url, pop) { if (pop) location.reload(); else location.assign(url); }
  function go(url, how) {  // how: "push" (a tap) or "pop" (back / forward; `y` is where the reader was)
    var mine = ++seq, pop = how !== "push";
    var y = pop && history.state && history.state.y || 0;
    var again = url === location.pathname + location.search;  // the tab already showing: its entry is replaced, as a full load does
    if (!pop) history.replaceState({ hub: 1, y: win.scrollY }, "", location.href);
    return take(url).then(function (got) {
      if (mine !== seq) return;
      var at = new URL(got.url, location.href);
      var next = got.ok && at.pathname + at.search === url ? new DOMParser().parseFromString(got.text, "text/html") : null;
      if (!next || !next.querySelector("main.page") || !next.getElementById("screen-scripts") || next.querySelector('meta[name="own-load"]') || shellOf(next) !== shell) return full(got.url || url, pop);
      var late = new Promise(function (_, no) { setTimeout(no, GIVE_UP_MS); });  // a stalled file: load the page whole instead
      return Promise.race([Promise.all([styles(next), ready]), late]).then(function (both) {
        var sheets = both[0];
        if (mine !== seq) { sheets.forEach(function (el) { el.remove(); }); return; }
        if (!pop) history[again ? "replaceState" : "pushState"]({ hub: 1, y: 0 }, "", url);
        here = url;
        show(next, sheets);
        win.scrollTo(0, y);
      });
    }).catch(function () { if (mine === seq) full(url, pop); });
  }

  // ---------------------------------------------------------------- taps
  var TABS = ".tabbar a[href], .side .nav a[href], .sheet a[href]";
  // INPAGE-NAV: a link inside a screen (Rules presets and chips, list rows, the mode pill) goes the same way as a tab: the content is swapped,
  // not the page. Left alone on purpose: a link that has its own behaviour (htmx, a download, a new window), data-load="full" on the link or
  // anything around it, a jump inside the page (#), and every path that is not a console screen.
  var IN_PAGE = "main.page a[href], .mode-host a[href]";
  var FILES = /^\/dashboard\/(attachments\/|work\/directives\/[^?]*\/files\/)/i;  // what a link there opens is a file, not a screen: it loads whole
  function target(e) {  // the console path a tap on a menu entry or an in-page link goes to, or nothing
    var a = e.target && e.target.closest && e.target.closest(TABS + ", " + IN_PAGE);
    if (!a || a.target || a.getAttribute("data-load") === "full" || e.button > 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return null;
    if (a.closest('[data-load="full"]') || a.hasAttribute("download") || a.hasAttribute("hx-get") || a.hasAttribute("hx-post") || a.hasAttribute("hx-boost") || a.closest("[hx-boost]")) return null;
    var href = a.getAttribute("href");
    if (FILES.test(href)) return null;
    return /^\/dashboard(\/[a-z0-9\/_-]*)?(\?[A-Za-z0-9_.~%:=&+,\/-]*)?$/i.test(href) ? { a: a, url: href, tab: a.matches(TABS) } : null;
  }
  var lit = null;
  function light(a) {
    unlight();
    var url = a.getAttribute("href"), all = $$(".tabbar a, .tabbar button, .side .nav a");
    lit = all.map(function (el) { return [el, el.classList.contains("on")]; });
    var more = a.closest(".sheet");
    all.forEach(function (el) { el.classList.toggle("on", el.getAttribute("href") === url || !!(more && el.getAttribute("data-act") === "more")); });
  }
  function unlight() { if (lit) lit.forEach(function (x) { x[0].classList.toggle("on", x[1]); }); lit = null; }
  var waiting = null;
  doc.addEventListener("pointerdown", function (e) {
    var t = target(e); if (!t || !shell) return;
    if (waiting) clearTimeout(waiting);
    if (t.tab) light(t.a);
    prefetch(t.url);
  }, true);
  doc.addEventListener("pointercancel", function () { unlight(); }, true);  // the finger turned out to be scrolling
  doc.addEventListener("pointerup", function () {
    if (lit) waiting = setTimeout(unlight, 600);  // lifted somewhere else: no click follows
  }, true);
  doc.addEventListener("click", function (e) {
    var t = target(e); if (!t || e.defaultPrevented || !shell) return;
    e.preventDefault();
    if (waiting) clearTimeout(waiting);
    if (t.tab && !lit) light(t.a);
    lit = null;
    doc.body.classList.remove("sheet-open");
    go(t.url, "push");
  });
  // back and forward are drawn here too (before htmx's own history handling, which would restore a stored copy of the page)
  win.addEventListener("popstate", function (e) {
    var url = location.pathname + location.search;
    if (!e.state && url === here && location.hash) return;  // a jump inside the page
    e.stopImmediatePropagation();
    here = url;
    if (!shell) return location.reload();
    go(url, "pop");
  });

  function boot() {
    if (shell !== null) return;
    shell = doc.querySelector("main.page") && doc.getElementById("screen-scripts") && !doc.querySelector('meta[name="own-load"]') && win.htmx ? shellOf(doc) : "";
    if ("scrollRestoration" in history) history.scrollRestoration = "manual";
    history.replaceState({ hub: 1, y: win.scrollY }, "", location.href);
    if (shell) {
      var idle = function () { setTimeout(warm, 800); };
      if (doc.readyState === "complete") idle(); else win.addEventListener("load", idle);
    }
  }
  function warm() {  // static files only (versioned, kept by the browser): never a page, so nothing shown can go stale
    var urls = (doc.getElementById("screen-scripts").getAttribute("data-warm") || "").split(/\s+/).filter(Boolean);
    (function next() {
      var url = urls.shift();
      if (url) fetch(url, { credentials: "same-origin" }).then(function (r) { return r.text(); }).then(next, next);
    })();
  }
  if (doc.readyState === "loading") doc.addEventListener("DOMContentLoaded", boot); else boot();
  win.HubNav = { go: go, ready: function () { return ready; } };  // ready(): the screen showing has run its scripts, so its buttons are heard
})();
