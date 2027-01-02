/* HOME-PHONE: the four screens of Home on a phone. The words come from #ph-data, which only a phone fetches: at first, and after
   each redraw of the body (every 30 s and after a press). This frame is
   not redrawn, so the screen, the card and typed words stay. A card is the answer drawer's data, loaded once until it is answered
   or put later. "Later" only changes the order here: it answers and hides nothing. */
(function () {
  "use strict";
  var doc = document, ph = doc.getElementById("ph");
  var small = matchMedia("(max-width: 760px)");
  if (!ph) return;
  function id(x) { return doc.getElementById(x); }
  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  var page = ph.closest(".hx"), pages = id("ph-pages"), card = id("ph-card"), sheet = id("ph-sheet"), toast = id("ph-toast");
  var tabs = [].slice.call(ph.querySelectorAll("[role=tab]"));
  var cards = [], later = [], shown = null, drawn = {}, note = false, undo = null, timer = 0, sending = null;

  function data() { return id("ph-data"); }
  function order() {  /* as Needs you has them; what was put later comes after, in the order it was put */
    var put = later.filter(function (k) { return cards.some(function (c) { return c.key === k; }); });
    return cards.filter(function (c) { return put.indexOf(c.key) < 0; }).map(function (c) { return c.key; }).concat(put);
  }
  function say(text, back) {
    toast.querySelector("span").textContent = text; undo = back || null; id("ph-undo").hidden = !back; toast.hidden = false;
    clearTimeout(timer); timer = setTimeout(function () { toast.hidden = true; }, 5000);
  }
  function deck(again) {
    var keys = order(), key = keys[0] || null;
    id("ph-deck").classList.toggle("more", keys.length > 1);
    if (!key) {
      if (shown !== "" || again) { card.textContent = ""; var x = el("article", "ph-c clear"); x.appendChild(el("b", "", "All clear")); x.appendChild(el("p", "", "Nothing waits for you.")); card.appendChild(x); }
      shown = ""; return;
    }
    if (key === shown && !again) return;  /* the card he is on stays as it is */
    shown = key; card.classList.add("wait");
    window.htmx.ajax("GET", "/dashboard/home-next/card/" + encodeURIComponent(key), { target: "#ph-card", swap: "innerHTML" })
      .then(function () { card.classList.remove("wait"); card.style.transform = ""; segments(); waits(); });
  }
  /* which of the questions this is: a segment each up to ten, then "1 of 40" */
  function segments() {
    var c = card.querySelector(".ph-c"), at = cards.map(function (x) { return x.key; }).indexOf(shown), old = card.querySelector(".ph-bars");
    if (old) old.remove();
    var mid = c && c.querySelector(".ph-mid");  /* words that go on below are faded at the edge */
    if (mid) { var fade = function () { mid.classList.toggle("more", mid.scrollHeight - mid.scrollTop - mid.clientHeight > 6); }; mid.onscroll = fade; window.requestAnimationFrame(fade); }
    if (!c || at < 0 || cards.length < 2) return;
    var bars = el("div", "ph-bars");
    bars.setAttribute("aria-label", "Question " + (at + 1) + " of " + cards.length);
    if (cards.length > 10) bars.appendChild(el("span", "", (at + 1) + " of " + cards.length));
    else cards.forEach(function (_, i) { bars.appendChild(el("i", i === at ? "on" : "")); });
    c.insertBefore(bars, c.firstChild);
  }
  function copy(name, into) {
    var from = data().querySelector('[data-ph="' + name + '"]');
    if (!from || drawn[name] === from.innerHTML) return;  /* unchanged: the reader keeps his place */
    drawn[name] = from.innerHTML;
    into.textContent = "";
    [].forEach.call(from.childNodes, function (n) { into.appendChild(n.cloneNode(true)); });
    window.htmx.process(into);
  }
  /* the waiting chats show in whole rows, up to seven, as many as there is room for; beside a question one or two, so its
     answers stay in sight. The rest scroll. */
  function waits() {
    var box = id("ph-waits"), rows = box.querySelectorAll("p");
    if (!rows.length || !small.matches) { box.style.maxHeight = ""; return; }
    var most = order().length ? (window.innerHeight < 700 ? 1 : 2) : 7;
    var room = box.closest("section").getBoundingClientRect().bottom - box.getBoundingClientRect().top - 8;
    var top = rows[0].offsetTop, height = rows[0].offsetHeight;
    for (var i = 1; i < rows.length && i < most; i++) {
      var to = rows[i].offsetTop - top + rows[i].offsetHeight;
      if (to > room) break;
      height = to;
    }
    box.style.maxHeight = height + "px";
  }
  window.addEventListener("resize", waits);
  var loading = false, again = false, retry = 0;
  function load() {  /* one at a time; a change while one is under way asks once more after it */
    if (loading) { again = true; return; }
    loading = true; clearTimeout(retry);
    var done = function () {
      loading = false;
      if (data() && data().hasAttribute("data-say")) apply(); else if (!data() || !data().hasAttribute("data-off")) failed();
      if (again) { again = false; load(); }
    };
    /* a source of its own: sharing one with the card's request, htmx would queue this and call it done at once */
    window.htmx.ajax("GET", "/dashboard/home-next/phone", { source: id("ph-fetch"), target: "#ph-data", swap: "outerHTML" }).then(done, done);
  }
  function failed() {  /* nothing came: say so where "Loading" stood and ask again */
    var w = ph.querySelector('[data-qa="ph-wait"] p');
    if (w) w.textContent = "Could not load. Trying again.";
    retry = setTimeout(load, 8000);
  }
  function apply() {
    var d = data();
    if (!d || !d.hasAttribute("data-say")) return;
    id("ph-say").textContent = d.getAttribute("data-say"); id("ph-sub").textContent = d.getAttribute("data-sub");
    var pct = d.getAttribute("data-plan"), ring = id("ph-ring");
    ring.hidden = pct === null;
    if (pct !== null) {
      var known = pct !== "–";
      ring.querySelector("span").textContent = known ? pct + "%" : pct;
      ring.querySelector(".f").style.strokeDasharray = (known ? 119.4 * Math.min(100, pct) / 100 : 0) + " 119.4";
      ring.classList.toggle("old", d.hasAttribute("data-plan-old"));
    }
    var was = shown;
    cards = [].map.call(d.querySelectorAll("[data-card]"), function (b) { return { key: b.getAttribute("data-card"), title: b.getAttribute("data-title"), under: b.getAttribute("data-under") }; });
    id("ph-all").hidden = !cards.length;
    copy("waitsn", id("ph-waits-n")); copy("waits", id("ph-waits")); copy("lanes", id("ph-lanes")); copy("today", id("ph-today")); copy("teams", id("ph-teams")); copy("news", id("ph-news")); copy("rest", id("ph-rest"));
    deck(false); segments(); waits();
    if (was && shown !== was && !cards.some(function (c) { return c.key === was; })) say("Done. It no longer waits for you.");
  }

  function putLater() {
    if (!shown) return;
    var key = shown;
    later = later.filter(function (k) { return k !== key; }); later.push(key);
    deck(true);
    say("Later: it stays in the list.", function () { later = later.filter(function (k) { return k !== key; }); deck(true); });
  }
  function go(i) { pages.scrollTo({ left: i * pages.clientWidth, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" }); }
  tabs.forEach(function (b, i) { b.addEventListener("click", function () { go(i); }); });
  pages.addEventListener("scroll", function () {
    var at = Math.round(pages.scrollLeft / (pages.clientWidth || 1));
    tabs.forEach(function (b, i) { b.setAttribute("aria-selected", i === at ? "true" : "false"); });
  }, { passive: true });

  function open(kind) {
    var title = kind === "plan" ? "Claude plan" : "All " + cards.length, body = id("ph-sheet-body");
    sheet.querySelector("h3").textContent = title; body.textContent = "";
    if (kind === "plan") {  /* the page's own plan meter, which this screen hides */
      var meter = doc.querySelector("#hx-root .h-plans");
      if (meter) [].forEach.call(meter.childNodes, function (n) { body.appendChild(n.cloneNode(true)); });
      else body.appendChild(el("p", "n-empty", "No plan reading."));
    }
    else {
      order().forEach(function (k) {
        var c = cards.filter(function (x) { return x.key === k; })[0], b = el("button", "ph-row");
        b.type = "button"; b.appendChild(el("strong", "", c.title)); b.appendChild(el("small", "", c.under));
        b.addEventListener("click", function () {  /* that one comes to the front; those before it wait behind */
          var keys = order(), n = keys.indexOf(k);
          later = later.filter(function (x) { return keys.slice(0, n).indexOf(x) < 0; }).concat(keys.slice(0, n));
          sheet.hidden = true; deck(true); go(0);
        });
        body.appendChild(b);
      });
      var rest = data() && data().querySelector('[data-ph="rest"]');
      if (rest) [].forEach.call(rest.childNodes, function (n) { body.appendChild(n.cloneNode(true)); });
      window.htmx.process(body);
    }
    sheet.hidden = false; id("ph-close").focus();
  }
  function mode(n) {
    note = n;
    id("ph-mj").setAttribute("aria-pressed", n ? "false" : "true"); id("ph-mn").setAttribute("aria-pressed", n ? "true" : "false");
    id("ph-text").placeholder = n ? "Add to scratch pad" : "Ask Jarvis, or @ an agent";
    if (!n) page.classList.remove("ph-notes");
  }
  function above() {
    var pad = id("scratch");
    if (pad) pad.style.bottom = page.classList.contains("ph-notes") ? window.innerHeight - id("ph-ask").getBoundingClientRect().top + 6 + "px" : "";
  }
  ph.addEventListener("click", function (e) {
    var t = e.target.closest("button, a");
    if (!t) return;
    if (t.hasAttribute("data-ph-sheet")) open(t.getAttribute("data-ph-sheet"));
    else if (t.hasAttribute("data-ph-later")) putLater();
    else if (t.hasAttribute("data-ph-go")) go(+t.getAttribute("data-ph-go"));
    else if (t.id === "ph-close") sheet.hidden = true;
    else if (t.id === "ph-undo") { toast.hidden = true; if (undo) undo(); }
    else if (t.id === "ph-mj") mode(false);
    else if (t.id === "ph-mn") { if (note) page.classList.toggle("ph-notes"); else { mode(true); page.classList.add("ph-notes"); } above(); }
  });
  id("ph-ask").addEventListener("submit", function (e) {  /* the words go through the forms Home already has: same routes, same checks */
    e.preventDefault();
    var box = id("ph-text"), words = box.value.trim(), form = id(note ? "pad-form" : "hm-cmd");
    if (!words || !form || sending) return;
    var to = form.querySelector("textarea");
    to.value = words; to.dispatchEvent(new Event("input", { bubbles: true }));
    sending = { form: form.id, words: words };
    say(note ? "Keeping…" : "Sending…");
    form.requestSubmit(); box.blur();
  });
  /* the words leave the box only when the hub has taken them; refused or lost, they stay and it says why */
  doc.addEventListener("htmx:afterRequest", function (e) {
    var c = e.detail.requestConfig, x = e.detail.xhr;
    if (!sending || !c || !c.elt || c.elt.id !== sending.form) return;
    var pad = sending.form === "pad-form", words = sending.words, box = id("ph-text");
    var why = doc.querySelector(pad ? '[data-qa="pad-error"]' : "#hm-reply .hm-reply.err");
    sending = null;
    if (x && x.status === 200 && !why) {
      if (box.value.trim() === words) box.value = "";
      say(pad ? "Kept on the scratch pad." : "Sent.");
    } else say((pad ? "Not kept. " : "Not sent. ") + (why ? why.textContent.trim().replace(/^Not sent: /, "") : "The hub did not answer."));
  });

  /* a swipe on the card puts it later; up and down still scrolls its words, and the page does not turn under it */
  var x0 = 0, y0 = 0, dx = 0, on = false, drag = false;
  card.addEventListener("pointerdown", function (e) { x0 = e.clientX; y0 = e.clientY; dx = 0; drag = false; on = cards.length > 1; });
  card.addEventListener("pointermove", function (e) {
    if (!on) return;
    dx = e.clientX - x0;
    if (!drag) { if (Math.abs(dx) < 12 || Math.abs(dx) < Math.abs(e.clientY - y0)) return; drag = true; card.setPointerCapture(e.pointerId); }
    card.style.transform = "translateX(" + dx + "px) rotate(" + dx / 40 + "deg)";
  });
  function drop(e) {
    if (!on) return;
    on = false;
    if (!drag) return;
    card.style.transform = "";
    if (e.type === "pointerup" && Math.abs(dx) > 90) putLater();
  }
  card.addEventListener("pointerup", drop); card.addEventListener("pointercancel", drop);
  card.addEventListener("click", function (e) { if (drag) { drag = false; e.preventDefault(); e.stopPropagation(); } }, true);

  /* the frame fills what is left between the bar at the top and the tabs; with the keyboard up it ends above the keyboard */
  function fit() {
    if (!small.matches) return;
    var main = doc.querySelector("main.page"), bar = doc.querySelector(".tabbar"), vv = window.visualViewport;
    var top = Math.max(0, main.getBoundingClientRect().top + window.scrollY);
    var tabTop = bar && bar.offsetHeight ? window.innerHeight - bar.getBoundingClientRect().top : 0;
    var keys = vv ? Math.max(0, window.innerHeight - vv.height - vv.offsetTop) : 0;
    ph.style.top = top + "px";
    ph.style.bottom = (keys > 80 ? keys : tabTop) + "px";
  }
  if (window.visualViewport) { window.visualViewport.addEventListener("resize", fit); window.visualViewport.addEventListener("scroll", fit); }
  window.addEventListener("resize", fit);
  /* /dashboard#scratch (the iPhone widget's "Add a note"): the notes open and the box takes the next words. A computer goes to its
     scratch pad by the address alone. */
  function asked() {
    if (!small.matches || location.hash !== "#scratch") return;
    go(0); mode(true); page.classList.add("ph-notes"); above();
    /* after the browser's own move to "#scratch", which takes the focus to the page */
    var take = function () { setTimeout(function () { above(); id("ph-text").focus({ preventScroll: true }); }, 100); };
    if (doc.readyState === "complete") take(); else window.addEventListener("load", take, { once: true });
  }
  window.addEventListener("hashchange", asked);
  function start() { if (!small.matches) return; fit(); load(); asked(); }
  small.addEventListener("change", start);
  doc.addEventListener("htmx:afterSettle", function (e) {
    if (small.matches && e.target && e.target.id === "hx-root") load();  /* the body was drawn anew: so is the phone's copy */
  });
  start();
})();
