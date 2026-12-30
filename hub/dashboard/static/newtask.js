// WORK-PROJECTS W2: the New task drawer. teams.js opens and closes it; this sends it, keeps "Goes to" right for the chosen
// project and offers Undo. No inline script (CSP); text is only ever written with textContent. nav.js runs this again on every
// visit and takes its listeners away on leaving: never guard against a second run.
(function () {
  "use strict";
  var doc = document, asking = null;
  function place(form) { // "Who does it" and "Who checks it" belong to the project: take them from the fragment's template
    var t = form.querySelector("template[data-who]"), box = form.querySelector("#nt-who");
    if (t && box) box.replaceChildren(t.content.cloneNode(true));
  }
  function send(url, body) {
    return fetch(url, { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded" }, body: body });
  }
  function said(html) { try { return (new DOMParser().parseFromString(html, "text/html").body.textContent || "").trim(); } catch (e) { return "request refused"; } }
  function redraw() { Array.prototype.forEach.call(doc.querySelectorAll(".hx-region"), function (r) { if (window.htmx) window.htmx.trigger(r, "refresh"); }); }
  function toast(text, taskId) {
    var old = doc.querySelector(".toast.nt-toast"); if (old) old.remove();
    var d = doc.createElement("div"); d.className = "toast nt-toast"; d.setAttribute("role", "status");
    var s = doc.createElement("span"); s.textContent = text; d.appendChild(s);
    if (taskId) {
      var b = doc.createElement("button"); b.type = "button"; b.className = "t-btn"; b.textContent = "Undo";
      b.addEventListener("click", function () {
        b.disabled = true;
        send("/dashboard/work/tasks/" + encodeURIComponent(taskId) + "/undo", "").then(function (r) {
          return r.text().then(function (h) { toast(r.ok ? "Taken back." : said(h)); redraw(); });
        }).catch(function () { toast("The request did not reach the hub."); });
      });
      d.appendChild(b);
    }
    doc.body.appendChild(d); setTimeout(function () { d.remove(); }, 12000);
  }
  doc.addEventListener("htmx:afterSwap", function (e) {
    var f = e.target.querySelector ? e.target.querySelector("form[data-newtask]") : null;
    if (f) place(f);
  });
  doc.addEventListener("change", function (e) {
    var sel = e.target, form = sel.closest ? sel.closest("form[data-newtask]") : null;
    if (form && sel.type === "file") { Array.prototype.forEach.call(form.querySelectorAll(".dr-body > p.err"), function (e) { e.hidden = true; }); return; }
    if (!form || sel.name !== "project") return;
    var go = form.querySelector("[type=submit]"); go.disabled = true;
    if (asking) asking.abort();
    var mine = asking = new AbortController();
    fetch("/dashboard/work/tasks/new/goes?project=" + encodeURIComponent(sel.value), { credentials: "same-origin", headers: { "HX-Request": "true" }, signal: mine.signal })
      .then(function (r) { if (!r.ok) throw new Error("refused"); return r.text(); })
      .then(function (html) { // our own server's autoescaped fragment
        var d = new DOMParser().parseFromString(html, "text/html"), box = form.querySelector("#nt-goes");
        box.replaceChildren.apply(box, Array.prototype.slice.call(d.head.childNodes).concat(Array.prototype.slice.call(d.body.childNodes)));
        place(form); go.disabled = false;
      }).catch(function () { if (!mine.signal.aborted) go.disabled = false; });
  });
  doc.addEventListener("keydown", function (e) { // Enter adds, Shift+Enter is a new line in "What needs doing?"
    if (e.key !== "Enter" || e.shiftKey || !e.target.matches || !e.target.matches("form[data-newtask] textarea[name=title]")) return;
    e.preventDefault(); e.target.form.requestSubmit();
  });
  doc.addEventListener("submit", function (e) {
    var form = e.target.closest ? e.target.closest("form[data-newtask]") : null;
    if (!form) return;
    e.preventDefault();
    var go = form.querySelector("[type=submit]"), err = form.querySelector(".dr-body > p.err[hidden], .dr-body > p.err:last-child");
    if (go.disabled) return;
    go.disabled = true; err.hidden = true;
    var picked = form.querySelector("input[type=file]"), files = picked ? Array.prototype.slice.call(picked.files) : [];
    function failed(m) { err.textContent = m; err.hidden = false; go.disabled = false; err.scrollIntoView({ block: "nearest" }); }
    if (files.length > 5) { failed("At most 5 files."); return; } // before anything is sent up
    var big = files.filter(function (f) { return f.size > 25 * 1024 * 1024; })[0];
    if (big) { failed(big.name + " is over 25 MB."); return; }
    // as multipart, for the files; no Content-Type of our own, the browser writes the boundary
    fetch(form.getAttribute("action"), { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true" }, body: new FormData(form) }).then(function (r) {
      return r.text().then(function (h) {
        if (!r.ok) { failed(said(h)); return; }
        var a = JSON.parse(h);
        var x = form.querySelector("[data-close]"); if (x) x.click();
        toast(a.said, a.id); redraw();
      });
    }).catch(function () { failed("The request did not reach the hub. Try again."); });
  });
})();
