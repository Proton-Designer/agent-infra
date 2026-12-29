/* CHAT-LIVE-RECONNECT: the console's live streams. An EventSource that gets a non-200 answer (Tailscale's 502 while the hub
   restarts) closes FOR GOOD, so every stream is opened here: one per address per page, opened again after 1-2-4-8-16-30 s (with
   jitter), and at once when the browser comes back online or the tab is shown again.

   Live.stream(url, handlers) -> {close()}. A handler named after a server event gets that event. Also:
     onUp()    the stream is open
     onDown()  it has been down for more than 3 s (never for a blip)
     onBack()  it is open again after being down: fetch what was missed
   nav.js leaving a screen ends every stream; the next screen subscribes again. */
(function () {
  "use strict";
  var doc = document, win = window, conns = {};
  var STEPS = [1, 2, 4, 8, 16, 30], SHOW_AFTER = 3000, LIFE = ["onUp", "onDown", "onBack"];
  function delay(tries) { return Math.round(STEPS[Math.min(tries, STEPS.length - 1)] * 1000 * (0.7 + Math.random() * 0.3)); }
  function call(c, name, arg) {
    c.subs.slice().forEach(function (h) { if (h[name]) { try { h[name](arg); } catch (x) { if (win.console) console.error(x); } } });
  }
  function listen(c, handlers) {
    Object.keys(handlers).forEach(function (name) {
      if (LIFE.indexOf(name) >= 0 || c.names[name]) return;
      c.names[name] = true;
      var es = c.es;
      es.addEventListener(name, function (e) { if (es === c.es) call(c, name, e); });
    });
  }
  function down(c) {
    c.dropped = true;
    if (!c.show && !c.shown) c.show = setTimeout(function () { c.show = 0; c.shown = true; call(c, "onDown"); }, SHOW_AFTER);
  }
  function retry(c) {
    if (!c.timer) c.timer = setTimeout(function () { c.timer = 0; open(c); }, delay(c.tries++));
  }
  function open(c) {
    clearTimeout(c.timer); c.timer = 0;
    if (c.es) c.es.close();
    var es = new win.EventSource(c.url);
    c.es = es; c.names = {};
    c.subs.forEach(function (h) { listen(c, h); });
    es.addEventListener("open", function () {
      if (es !== c.es) return;
      c.tries = 0; clearTimeout(c.show); c.show = 0; c.shown = false;
      call(c, "onUp");
      if (c.dropped) { c.dropped = false; call(c, "onBack"); }
    });
    es.addEventListener("error", function () {  // CONNECTING: the browser retries by itself; CLOSED: it never will
      if (es !== c.es) return;
      down(c); if (es.readyState === 2) retry(c);
    });
    es.addEventListener("lagging", function () {  // the hub dropped events and ends this stream: open again and catch up
      if (es !== c.es) return;
      es.close(); down(c); retry(c);
    });
  }
  function end(url) {
    var c = conns[url]; if (!c) return;
    clearTimeout(c.timer); clearTimeout(c.show); c.es.close(); c.es = null; delete conns[url];
  }
  function wake() { Object.keys(conns).forEach(function (u) { if (conns[u].es.readyState === 2) open(conns[u]); }); }
  win.addEventListener("online", wake);
  doc.addEventListener("visibilitychange", function () { if (!doc.hidden) wake(); });
  doc.addEventListener("hub:leave", function () { Object.keys(conns).forEach(end); });

  var Live = { delay: delay };
  Live.stream = function (url, handlers) {
    if (!win.EventSource) return { close: function () {} };
    var c = conns[url];
    if (!c) { c = conns[url] = { url: url, subs: [handlers], tries: 0 }; open(c); }
    else {
      c.subs.push(handlers); listen(c, handlers);
      if (c.es.readyState === 1 && handlers.onUp) handlers.onUp();
      else if (c.es.readyState === 2) open(c);
    }
    return {
      close: function () {
        if (conns[url] !== c) return;
        var i = c.subs.indexOf(handlers); if (i >= 0) c.subs.splice(i, 1);
        if (!c.subs.length) end(url);
      }
    };
  };
  // Put the rows of `fresh` (a freshly fetched copy of the conversation) that `feed` lacks into it, in seq order.
  Live.merge = function (feed, fresh) {
    if (!feed || !fresh) return 0;
    var have = {}, added = 0;
    Array.prototype.forEach.call(feed.querySelectorAll(":scope > li[data-id]"), function (li) { have[li.getAttribute("data-id")] = true; });
    Array.prototype.forEach.call(fresh.querySelectorAll(":scope > li.msg[data-id]"), function (li) {
      if (have[li.getAttribute("data-id")]) return;
      var seq = Number(li.getAttribute("data-seq")), after = null;
      Array.prototype.some.call(feed.querySelectorAll(":scope > li.msg[data-seq]"), function (o) {
        if (Number(o.getAttribute("data-seq")) > seq) { after = o; return true; }
        return false;
      });
      var empty = feed.querySelector(":scope > li.empty"); if (empty) empty.remove();
      feed.insertBefore(doc.importNode(li, true), after); added++;
    });
    return added;
  };
  // the fragment at `url`, as a document; null when the hub did not answer
  Live.page = function (url) {
    return fetch(url, { credentials: "same-origin", headers: { "HX-Request": "true" } })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (t) { return t === null ? null : new DOMParser().parseFromString(t, "text/html"); })
      .catch(function () { return null; });
  };
  win.Live = Live;
})();
