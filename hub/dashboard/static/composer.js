/* The shared message composer (TASK-165). Every chat box in the console is a form with `data-composer`:
   - voice dictation (mic button, browser speech recognition, live interim text; hidden when the browser has none)
   - attachments: paperclip (any file), drag-and-drop onto the chat, and pasted images; chips with a remove (x) and upload
     progress. Files are uploaded first (one request each), then the form posts with the attachment ids in `attachments`.
   Nothing here renders peer text as HTML: names and sizes go through textContent. Thumbnails use the same-origin download URL
   (the console CSP has no blob:/data: images), so a thumbnail appears once the upload is done.
   Form attributes: data-attach-url (default /dashboard/attachments), data-attach-target (room id) or data-attach-dm (agent id);
   either may be changed later (the team Messages switcher does) and is read at upload time.
   Upload contract (wip/contract-165.md): POST {url}?room=<room>|to=<agent> multipart `file` -> 201 {id, name, mime, size, image};
   GET {url}/{id} (?download=1 saves). The send form carries one hidden `attachments` input per id (a repeated form field). */
(function () {
  "use strict";
  var doc = document, MAX_FILES = 5, MAX_BYTES = 25 * 1024 * 1024;
  function icon(id) {  // the console's line icons (_os_icons.html)
    var NS = "http://www.w3.org/2000/svg", svg = document.createElementNS(NS, "svg"), use = document.createElementNS(NS, "use");
    svg.setAttribute("class", "ic"); svg.setAttribute("aria-hidden", "true"); use.setAttribute("href", "#" + id); svg.appendChild(use);
    return svg;
  }
  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function size(n) { return n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(0) + " KB" : (n / 1048576).toFixed(1) + " MB"; }
  function isImage(mime) { return /^image\/(png|jpe?g|gif|webp|avif|bmp)$/i.test(mime || ""); }
  function toast(msg) { var t = doc.getElementById("toast"); if (t) { t.textContent = msg; t.hidden = false; clearTimeout(toast.t); toast.t = setTimeout(function () { t.hidden = true; }, 3500); } }

  // a phone or tablet without a keyboard: the return key writes a new line there
  function touch() { return !!(window.matchMedia && window.matchMedia("(hover:none) and (pointer:coarse)").matches); }
  // what was typed and not sent stays with its conversation (this browser only), over a reload or a look at another chat
  function draft(id, text) {
    try {
      if (text === undefined) return localStorage.getItem("draft." + id) || "";
      if (text.trim()) localStorage.setItem("draft." + id, text); else localStorage.removeItem("draft." + id);
      document.dispatchEvent(new CustomEvent("draft:changed"));
    } catch (e) { /* private mode: not kept */ }
    return "";
  }

  var DICTATE = true;  // voice dictation (TASK-165 deploy 2): the mic shows only where the browser has speech recognition
  var SR = window.SpeechRecognition || window.webkitSpeechRecognition;

  function init(form) {
    if (form.__composer) return; form.__composer = true;
    var ta = form.querySelector("textarea"); if (!ta) return;
    var base = form.getAttribute("data-attach-url") || "/dashboard/attachments";
    var cands = []; try { cands = JSON.parse(form.getAttribute("data-mentions") || "[]"); } catch (e) { /* none */ }
    var items = [];   // {name, mime, size, id, state: "up"|"ok"|"err", pct, image, preview}
    var send = form.querySelector("button.primary, button[type=submit]");
    var holder = el("span"); holder.hidden = true; form.appendChild(holder);  // one hidden `attachments` input per uploaded id (repeated form field)
    function ids() { return items.filter(function (i) { return i.state === "ok"; }).map(function (i) { return i.id; }); }
    var mentionsInput = form.querySelector("input[name=mentions]");
    // ---- ONE seamless bar: chips on top, then [attach][mic] [text] [send] inside a single rounded container
    var box = el("div", "cmp"), strip = el("div", "cmp-chips"); strip.setAttribute("aria-label", "Attachments"); strip.hidden = true;
    var row = el("div", "cmp-row"), left = el("div", "cmp-left"), field = el("div", "cmp-field"), mirror = el("div", "cmp-mirror"), right = el("div", "cmp-right");
    mirror.setAttribute("aria-hidden", "true");
    var file = el("input"); file.type = "file"; file.multiple = true; file.hidden = true;
    var clip = el("button", "cmp-btn"); clip.appendChild(icon("os-clip")); clip.type = "button"; clip.title = "Attach files or images"; clip.setAttribute("aria-label", "Attach a file");
    clip.addEventListener("click", function () { file.click(); });
    left.appendChild(clip); left.appendChild(file);
    if (SR && DICTATE) {
      var mic = el("button", "cmp-btn"); mic.appendChild(icon("os-mic")); mic.type = "button"; mic.title = "Dictate (press again to stop)"; mic.setAttribute("aria-label", "Dictate a message"); mic.setAttribute("aria-pressed", "false");
      left.appendChild(mic); dictation(mic, ta, form);
    }
    ta.parentNode.insertBefore(box, ta);
    field.appendChild(mirror); field.appendChild(ta); row.appendChild(left); row.appendChild(field);
    if (send) { send.classList.add("cmp-send"); right.appendChild(send); }
    row.appendChild(right); box.appendChild(strip); box.appendChild(row);
    var pop = el("ul", "cmp-pop"); pop.setAttribute("role", "listbox"); pop.setAttribute("aria-label", "Mention someone"); pop.hidden = true; field.appendChild(pop);
    var hint = el("div", "cmp-hint muted small", touch() ? "" : "Enter to send · Shift+Enter for a new line" + (cands.length ? " · @ to mention" : "")); box.insertAdjacentElement("afterend", hint);
    ta.rows = 1;

    // ---- auto-grow (1 line -> about 8) and the mention highlight behind the text
    function grow() {
      ta.style.height = "auto"; var cs = getComputedStyle(ta), lh = parseFloat(cs.lineHeight) || 20, max = lh * 8 + parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
      ta.style.height = Math.min(ta.scrollHeight, max) + "px"; ta.style.overflowY = ta.scrollHeight > max ? "auto" : "hidden"; mirror.scrollTop = ta.scrollTop;
    }
    function paint() {
      mirror.replaceChildren(); if (!cands.length || !window.Mentions) return;
      var t = ta.value, at = 0;
      window.Mentions.tokens(t, cands).forEach(function (k) {
        if (k.start > at) mirror.appendChild(doc.createTextNode(t.slice(at, k.start)));
        mirror.appendChild(el("mark", null, t.slice(k.start, k.end))); at = k.end;
      });
      mirror.appendChild(doc.createTextNode(t.slice(at) + "\u200b"));
    }
    var wasRequired = ta.required;
    function sync() {
      var busy = items.some(function (i) { return i.state === "up"; }), has = ta.value.trim().length > 0 || ids().length > 0;
      if (wasRequired) ta.required = !items.some(function (i) { return i.state === "ok"; });
      holder.replaceChildren.apply(holder, ids().map(function (id) { var h = el("input"); h.type = "hidden"; h.name = "attachments"; h.value = id; return h; }));
      if (mentionsInput && window.Mentions) mentionsInput.value = window.Mentions.parse(ta.value, cands).join(",");
      strip.hidden = !items.length;
      if (send) { send.disabled = busy || !has; if (busy) send.setAttribute("data-busy", "1"); else send.removeAttribute("data-busy"); }
    }
    function refresh() { grow(); paint(); sync(); }
    var key = form.id === "post-form" ? form.getAttribute("data-attach-target") || (form.getAttribute("data-attach-dm") ? "to:" + form.getAttribute("data-attach-dm") : "") : "";
    if (key) {
      if (form.hasAttribute("data-sent")) draft(key, "");
      else if (!ta.value) ta.value = draft(key);
      ta.addEventListener("input", function () { draft(key, ta.value); });
      form.addEventListener("htmx:afterRequest", function (e) { var x = e.detail && e.detail.xhr; if (e.detail.successful && x && x.getResponseHeader("HX-Redirect")) draft(key, ""); });  // the first message of a DM
    }
    ta.addEventListener("input", function () { refresh(); suggest(); });
    ta.addEventListener("scroll", function () { mirror.scrollTop = ta.scrollTop; }, { passive: true });
    ta.addEventListener("focus", function () { box.classList.add("focus"); });
    ta.addEventListener("blur", function () { box.classList.remove("focus"); setTimeout(closePop, 120); });
    if (window.ResizeObserver) new ResizeObserver(grow).observe(ta);

    // ---- @ autocomplete
    var shown = [], sel = 0, act = null;
    function closePop() { pop.hidden = true; shown = []; act = null; ta.removeAttribute("aria-activedescendant"); }
    function drawPop() {
      pop.replaceChildren();
      shown.forEach(function (c, n) {
        var li = el("li", "cmp-opt" + (n === sel ? " on" : "")); li.id = "mo" + n; li.setAttribute("role", "option"); li.setAttribute("aria-selected", n === sel ? "true" : "false");
        li.appendChild(el("b", null, "@" + c.name)); if (c.alias) li.appendChild(el("span", "muted small", " → " + c.id));
        li.addEventListener("mousedown", function (e) { e.preventDefault(); pick(n); });
        pop.appendChild(li);
      });
      pop.hidden = !shown.length; if (shown.length) ta.setAttribute("aria-activedescendant", "mo" + sel);
    }
    function suggest() {
      if (!cands.length || !window.Mentions) return;
      act = window.Mentions.active(ta.value, ta.selectionStart);
      shown = act ? window.Mentions.filter(cands, act.query, 6) : []; sel = 0; drawPop();
    }
    function pick(n) {
      var c = shown[n]; if (!c || !act) return;
      var r = window.Mentions.insert(ta.value, act, ta.selectionStart, c.name); ta.value = r.text; ta.setSelectionRange(r.caret, r.caret);
      closePop(); refresh(); ta.focus();
    }
    ta.addEventListener("keydown", function (e) {
      if (pop.hidden || !shown.length) return;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); sel = (sel + (e.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length; drawPop(); }
      else if (e.key === "Enter" || e.key === "Tab") { if (e.isComposing) return; e.preventDefault(); e.stopPropagation(); pick(sel); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closePop(); }
    }, true);

    // ---- attachments
    function chipFor(it) {
      var c = el("div", "cmp-chip" + (it.state === "err" ? " err" : "")), label = el("span", "cmp-name", it.name);
      if (it.state === "ok" && (it.image || it.preview || isImage(it.mime))) { var im = el("img"); im.alt = ""; im.src = base + "/" + encodeURIComponent(it.id) + (it.preview && !it.image ? "?preview=1" : ""); im.loading = "lazy"; c.appendChild(im); }
      c.appendChild(label); c.appendChild(el("span", "muted small", it.state === "up" ? it.pct + "%" : it.state === "err" ? (it.why || "failed") : size(it.size)));
      var x = el("button", "cmp-x", "×"); x.type = "button"; x.setAttribute("aria-label", "Remove " + it.name);
      x.addEventListener("click", function () { if (it.xhr) it.xhr.abort(); items.splice(items.indexOf(it), 1); draw(); });
      c.appendChild(x);
      if (it.state === "up") { var p = el("progress"); p.max = 100; p.value = it.pct; c.appendChild(p); }
      return c;
    }
    function draw() { strip.replaceChildren.apply(strip, items.map(chipFor)); sync(); }
    function add(files) {
      Array.prototype.forEach.call(files, function (f) {
        if (items.length >= MAX_FILES) { toast("At most " + MAX_FILES + " attachments per message."); return; }
        if (f.size > MAX_BYTES) { toast(f.name + " is over 25 MB."); return; }
        var it = { name: f.name || "pasted-image", mime: f.type || "", size: f.size, id: null, state: "up", pct: 0 };
        items.push(it); upload(it, f); draw();
      });
    }
    function upload(it, f) {
      var fd = new FormData(); fd.append("file", f, it.name);
      var room = form.getAttribute("data-attach-target"), dm = form.getAttribute("data-attach-dm");
      var q = room ? "?room=" + encodeURIComponent(room) : dm ? "?to=" + encodeURIComponent(dm) : "";
      var x = new XMLHttpRequest(); it.xhr = x; x.open("POST", base + q); x.withCredentials = true; x.setRequestHeader("HX-Request", "true");
      x.upload.onprogress = function (e) { if (e.lengthComputable) { it.pct = Math.round(100 * e.loaded / e.total); draw(); } };
      x.onload = function () {
        var j = null; try { j = JSON.parse(x.responseText); } catch (e) { /* not json */ }
        if (x.status >= 200 && x.status < 300 && j && j.id) { it.id = j.id; it.name = j.name || it.name; it.mime = j.mime || it.mime; it.size = j.size || it.size; it.image = !!j.image; it.preview = !!j.preview; it.state = "ok"; }
        else { it.state = "err"; it.why = (j && j.detail && (j.detail.message || j.detail)) || (j && j.error) || ("not uploaded (" + x.status + ")"); }
        draw();
      };
      x.onerror = function () { it.state = "err"; it.why = "the hub did not answer"; draw(); };
      x.send(fd);
    }
    file.addEventListener("change", function () { add(file.files); file.value = ""; });
    // Enter sends, Shift+Enter is a newline (#post-form and #lib-form have their own older handler in os.js / brain-viz.js)
    if (form.id !== "post-form" && form.id !== "lib-form") ta.addEventListener("keydown", function (e) {
      if (e.key !== "Enter" || e.shiftKey || e.isComposing || e.keyCode === 229) return;
      if (touch() && !e.metaKey && !e.ctrlKey) return;
      e.preventDefault(); if (send && send.disabled) return;
      if (form.requestSubmit) form.requestSubmit(); else if (send) send.click();
    });
    ta.addEventListener("paste", function (e) { var fs = e.clipboardData && e.clipboardData.files; if (fs && fs.length) { e.preventDefault(); add(fs); } });
    var zone = form.closest("[data-dropzone], .chat, .lib-chat") || form;
    ["dragenter", "dragover"].forEach(function (ev) { zone.addEventListener(ev, function (e) { if (e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], "Files") >= 0) { e.preventDefault(); zone.classList.add("cmp-drop"); } }); });
    ["dragleave", "drop"].forEach(function (ev) { zone.addEventListener(ev, function () { zone.classList.remove("cmp-drop"); }); });
    zone.addEventListener("drop", function (e) { if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) { e.preventDefault(); add(e.dataTransfer.files); } });
    form.addEventListener("submit", function (e) { if (items.some(function (i) { return i.state === "up"; })) { e.preventDefault(); e.stopImmediatePropagation(); toast("Still uploading…"); } }, true);
    form.addEventListener("htmx:beforeRequest", function (e) { if (items.some(function (i) { return i.state === "up"; })) { e.preventDefault(); toast("Still uploading…"); } });
    form.addEventListener("htmx:configRequest", function (e) { if (mentionsInput && e.detail && e.detail.parameters) e.detail.parameters.mentions = mentionsInput.value; });
    form.__composerClear = function () { items.length = 0; draw(); refresh(); };
    form.__attachments = function () { return ids(); };
    refresh();
  }

  // ---- dictation: live interim text into the box; the second press (or silence) stops it. Sending the message ends dictation at
  // once: what is in the box is what goes, and late results never write into the (cleared) box afterwards.
  function dictation(btn, ta, form) {
    var rec = null, base = "", finals = "";
    function set(on) { btn.classList.toggle("on", on); btn.setAttribute("aria-pressed", on ? "true" : "false"); btn.replaceChildren(icon(on ? "os-stop" : "os-mic")); }
    function put(interim) { var sep = base && !/\s$/.test(base) ? " " : ""; ta.value = base + sep + finals + interim; ta.dispatchEvent(new Event("input", { bubbles: true })); }
    function cut() {  // detach this recognizer: no more writes into the box, then abort it
      if (!rec) return; var r = rec; rec = null;
      r.onresult = r.onerror = r.onend = null; try { r.abort(); } catch (x) {} set(false);
    }
    btn.addEventListener("click", function () {
      if (rec) { rec.stop(); return; }
      var r = rec = new SR(); r.continuous = true; r.interimResults = true; r.lang = navigator.language || "en-US";
      base = ta.value; finals = "";
      r.onresult = function (e) {
        if (rec !== r) return;
        var interim = ""; finals = "";
        for (var i = 0; i < e.results.length; i++) { var x = e.results[i]; if (x.isFinal) finals += x[0].transcript; else interim += x[0].transcript; }
        put(interim);
      };
      r.onerror = function (e) { if (e.error === "aborted") return; toast(e.error === "not-allowed" || e.error === "service-not-allowed" ? "Microphone not allowed for this page." : e.error === "no-speech" ? "Heard nothing." : "Dictation: " + e.error); };
      r.onend = function () { if (rec !== r) return; put(""); rec = null; set(false); ta.focus(); };
      try { r.start(); set(true); } catch (x) { rec = null; set(false); }
    });
    if (form) {  // capture phase: runs before htmx reads the form, so the words already in the box are sent and nothing comes after
      form.addEventListener("submit", cut, true);
      form.addEventListener("htmx:beforeRequest", cut);
    }
    // the form is swapped out after a send (htmx): stop listening if the box leaves the page
    new MutationObserver(function () { if (rec && !doc.contains(ta)) cut(); }).observe(doc.body, { childList: true, subtree: true });
  }

  function scan(root) { Array.prototype.forEach.call((root || doc).querySelectorAll("form[data-composer]"), init); }
  doc.addEventListener("DOMContentLoaded", function () { scan(); });
  if (doc.readyState !== "loading") scan();
  doc.body && doc.body.addEventListener("htmx:afterSwap", function (e) { scan(e.target); });
  doc.addEventListener("htmx:afterSwap", function (e) { scan(e.target && e.target.parentNode ? e.target.parentNode : doc); });
  // the same attachment display the server templates draw, for messages that arrive live (names are peer text: textContent only)
  function renderAtts(list) {
    if (!list || !list.length) return null;
    var box = el("div", "atts");
    list.forEach(function (a) {
      var url = "/dashboard/attachments/" + encodeURIComponent(a.id);
      if (a.image || a.preview) {
        var pv = a.preview && !a.image ? "?preview=1" : "", l = el("a", "att-img"); l.href = url + pv; l.target = "_blank"; l.rel = "noopener"; l.title = a.name; var im = el("img"); im.src = url + pv; im.alt = a.name; im.loading = "lazy"; l.appendChild(im); box.appendChild(l);
        if (a.preview) { var dl = el("a", "att-dl", "⬇ " + a.name); dl.href = url + "?download=1"; dl.setAttribute("download", ""); dl.title = "Download the original"; box.appendChild(dl); }
      }
      else { var f = el("a", "att-file"); f.href = url + "?download=1"; f.setAttribute("download", ""); f.appendChild(el("span", null, "📄 " + a.name)); f.appendChild(doc.createTextNode(" ")); f.appendChild(el("small", "muted", size(a.size || 0))); box.appendChild(f); }
    });
    return box;
  }
  window.Composer = { draft: draft, touch: touch, renderAtts: renderAtts, init: init, scan: scan, dictationAvailable: !!SR };
})();
