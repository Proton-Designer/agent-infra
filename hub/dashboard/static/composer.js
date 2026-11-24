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
  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function size(n) { return n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(0) + " KB" : (n / 1048576).toFixed(1) + " MB"; }
  function isImage(mime) { return /^image\/(png|jpe?g|gif|webp|avif|bmp)$/i.test(mime || ""); }
  function toast(msg) { var t = doc.getElementById("toast"); if (t) { t.textContent = msg; t.hidden = false; clearTimeout(toast.t); toast.t = setTimeout(function () { t.hidden = true; }, 3500); } }

  var DICTATE = true;  // voice dictation (TASK-165 deploy 2): the mic shows only where the browser has speech recognition
  var SR = window.SpeechRecognition || window.webkitSpeechRecognition;

  function init(form) {
    if (form.__composer) return; form.__composer = true;
    var ta = form.querySelector("textarea"); if (!ta) return;
    var base = form.getAttribute("data-attach-url") || "/dashboard/attachments";
    var items = [];   // {key, name, mime, size, id, state: "up"|"ok"|"err", pct, chip}
    var holder = el("span"); holder.hidden = true; form.appendChild(holder);  // one hidden `attachments` input per uploaded id (repeated form field)
    function ids() { return items.filter(function (i) { return i.state === "ok"; }).map(function (i) { return i.id; }); }
    var hidden = { get value() { return ids().join(","); } };
    var strip = el("div", "cmp-chips"); strip.setAttribute("aria-label", "Attachments"); strip.hidden = true;
    var bar = el("div", "cmp-tools");
    var file = el("input"); file.type = "file"; file.multiple = true; file.hidden = true;
    var clip = el("button", "cmp-btn", "📎"); clip.type = "button"; clip.title = "Attach files or images"; clip.setAttribute("aria-label", "Attach a file");
    clip.addEventListener("click", function () { file.click(); });
    bar.appendChild(clip); bar.appendChild(file);
    var mic = null;
    if (SR && DICTATE) {
      mic = el("button", "cmp-btn", "🎤"); mic.type = "button"; mic.title = "Dictate (press again to stop)"; mic.setAttribute("aria-label", "Dictate a message"); mic.setAttribute("aria-pressed", "false");
      bar.appendChild(mic); dictation(mic, ta);
    }
    var hint = el("span", "cmp-hint muted small", "Drop, paste or attach files"); bar.appendChild(hint);
    // the tool row goes right above the textarea; the chips above that
    ta.parentNode.insertBefore(strip, ta); ta.parentNode.insertBefore(bar, ta.nextSibling);

    var wasRequired = ta.required;  // a message with only attachments is allowed: the box is not required while files are attached
    function sync() {
      if (wasRequired) ta.required = !items.some(function (i) { return i.state === "ok"; });
      holder.replaceChildren.apply(holder, ids().map(function (id) { var h = el("input"); h.type = "hidden"; h.name = "attachments"; h.value = id; return h; }));
      strip.hidden = !items.length;
      var busy = items.some(function (i) { return i.state === "up"; });
      $submit().disabled = busy; if (busy) $submit().setAttribute("data-busy", "1"); else $submit().removeAttribute("data-busy");
    }
    function $submit() { return form.querySelector("button.primary, button[type=submit]") || { disabled: false, setAttribute: function () {}, removeAttribute: function () {} }; }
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
        else { it.state = "err"; it.why = (j && j.detail && (j.detail.message || j.detail)) || ("not uploaded (" + x.status + ")"); }
        draw();
      };
      x.onerror = function () { it.state = "err"; it.why = "the hub did not answer"; draw(); };
      x.send(fd);
    }
    file.addEventListener("change", function () { add(file.files); file.value = ""; });
    // Enter sends, Shift+Enter is a newline (the older chat boxes, #post-form and #lib-form, have their own handler in os.js / brain-viz.js)
    if (form.id !== "post-form" && form.id !== "lib-form") ta.addEventListener("keydown", function (e) {
      if (e.key !== "Enter" || e.shiftKey || e.isComposing || e.keyCode === 229) return;
      e.preventDefault(); if (!ta.value.trim() && !hidden.value) return;
      if (form.requestSubmit) form.requestSubmit(); else { var b = form.querySelector("button.primary"); if (b) b.click(); }
    });
    // paste images (and files) straight into the box
    ta.addEventListener("paste", function (e) {
      var fs = e.clipboardData && e.clipboardData.files; if (fs && fs.length) { e.preventDefault(); add(fs); }
    });
    // drag and drop onto the whole chat (or just the form when there is no wrapper)
    var zone = form.closest("[data-dropzone], .chat, .lib-chat") || form;
    ["dragenter", "dragover"].forEach(function (ev) { zone.addEventListener(ev, function (e) { if (e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], "Files") >= 0) { e.preventDefault(); zone.classList.add("cmp-drop"); } }); });
    ["dragleave", "drop"].forEach(function (ev) { zone.addEventListener(ev, function () { zone.classList.remove("cmp-drop"); }); });
    zone.addEventListener("drop", function (e) { if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) { e.preventDefault(); add(e.dataTransfer.files); } });
    // a send that is still uploading must not go out without its files
    form.addEventListener("submit", function (e) { if (items.some(function (i) { return i.state === "up"; })) { e.preventDefault(); e.stopImmediatePropagation(); toast("Still uploading…"); } }, true);
    form.addEventListener("htmx:beforeRequest", function (e) { if (items.some(function (i) { return i.state === "up"; })) { e.preventDefault(); toast("Still uploading…"); } });
    form.__composerClear = function () { items.length = 0; draw(); };
    form.__attachments = function () { return ids(); };
    sync();
  }

  // ---- dictation: live interim text into the box; the second press (or silence) stops it
  function dictation(btn, ta) {
    var rec = null, base = "", finals = "";
    function set(on) { btn.classList.toggle("on", on); btn.setAttribute("aria-pressed", on ? "true" : "false"); btn.textContent = on ? "⏹" : "🎤"; }
    function put(interim) { var sep = base && !/\s$/.test(base) ? " " : ""; ta.value = base + sep + finals + interim; ta.dispatchEvent(new Event("input", { bubbles: true })); }
    btn.addEventListener("click", function () {
      if (rec) { rec.stop(); return; }
      rec = new SR(); rec.continuous = true; rec.interimResults = true; rec.lang = navigator.language || "en-US";
      base = ta.value; finals = "";
      rec.onresult = function (e) {
        var interim = ""; finals = "";
        for (var i = 0; i < e.results.length; i++) { var r = e.results[i]; if (r.isFinal) finals += r[0].transcript; else interim += r[0].transcript; }
        put(interim);
      };
      rec.onerror = function (e) { toast(e.error === "not-allowed" || e.error === "service-not-allowed" ? "Microphone not allowed for this page." : e.error === "no-speech" ? "Heard nothing." : "Dictation: " + e.error); };
      rec.onend = function () { put(""); rec = null; set(false); ta.focus(); };
      try { rec.start(); set(true); } catch (x) { rec = null; set(false); }
    });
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
  window.Composer = { renderAtts: renderAtts, init: init, scan: scan, dictationAvailable: !!SR };
})();
