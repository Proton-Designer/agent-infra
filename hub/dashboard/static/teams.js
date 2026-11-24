// Agent teams console behaviour (TASK-152): drawers, live regions over SSE, the New team wizard + provisioning progress, the New Directive form,
// the team pipeline (drag, keyboard, optimistic moves with rollback), Everyone filters. No inline script (CSP default-src 'self'); all
// untrusted text is only ever written with textContent.
(function () {
  "use strict";
  var doc = document;
  function $(s, c) { return (c || doc).querySelector(s); }
  function $$(s, c) { return Array.prototype.slice.call((c || doc).querySelectorAll(s)); }
  function el(tag, cls, text) { var e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function toast(t) { var d = el("div", "toast", t); d.setAttribute("role", "status"); doc.body.appendChild(d); setTimeout(function () { d.remove(); }, 3200); }
  function post(url, fields) {
    var f = new URLSearchParams(fields || {});
    return fetch(url, { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded" }, body: f.toString() });
  }
  function errText(html) { try { return (new DOMParser().parseFromString(html, "text/html").body.textContent || "").trim(); } catch (e) { return "request refused"; } }
  function refresh(sel) { $$(sel).forEach(function (r) { if (window.htmx) htmx.trigger(r, "refresh"); }); }

  // ---------------------------------------------------------------- drawers
  var drawer = $("#t-drawer"), scrim = $(".t-scrim");
  var opener = null, lastMoved = "", lastMovedAt = 0;
  function openDrawer(url) {
    if (!drawer || !window.htmx) return;
    opener = document.activeElement;
    htmx.ajax("GET", url, { target: "#t-drawer", swap: "innerHTML" }).then(function () {
      drawer.hidden = false; if (scrim) scrim.hidden = false;
      requestAnimationFrame(function () { drawer.classList.add("open"); });
      var f = $("input:not([type=hidden]):not([type=radio]),textarea", drawer); if (f) f.focus();
      initWizard(); initDirective();
    });
  }
  function closeDrawer() {
    if (!drawer) return; drawer.classList.remove("open");
    if (opener && opener.focus && doc.contains(opener)) opener.focus(); opener = null;
    setTimeout(function () { drawer.hidden = true; if (scrim) scrim.hidden = true; drawer.replaceChildren(); }, 240);
  }
  doc.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target.closest("[data-drawer]") : null;
    if (t) { e.preventDefault(); openDrawer(t.getAttribute("data-drawer")); return; }
    if (e.target.closest && (e.target.closest("[data-close]") || e.target === scrim)) { closeDrawer(); return; }
    var p = e.target.closest ? e.target.closest("[data-post]") : null;
    if (p) {
      p.classList.add("busy");
      post(p.getAttribute("data-post")).then(function (r) { return r.text().then(function (h) { return [r.ok, h]; }); }).then(function (x) {
        if (!x[0]) { toast(errText(x[1])); p.classList.remove("busy"); return; }
        var box = $("#team-controls"); if (box) { box.outerHTML = x[1]; }
        refresh("#hier,#tagents,#stats");
      }).catch(function () { p.classList.remove("busy"); toast("request failed"); });
    }
  });
  doc.addEventListener("keydown", function (e) {
    if (e.key === "Escape") { closeDrawer(); var m = $("#blockdlg"); if (m) m.hidden = true; }
    if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches(".t-node[data-drawer]")) { e.preventDefault(); openDrawer(e.target.getAttribute("data-drawer")); }
  });

  // ---------------------------------------------------------------- live regions (SSE, no polling)
  var MAP = { all: "#pipeline,#stats,#tdirs,#tagents,#team-needs,#health,#drows,#teams-region,#hier,#team-controls,#disc,#files", task: "#pipeline,#stats,#tdirs,#tagents,#team-needs,#health", directive: "#drows,#health,#tdirs,#stats", team: "#teams-region,#hier,#health,#tagents,#stats,#team-controls", discussion: "#disc" };
  if (window.EventSource && $$(".hx-region").length) {
    var timer = null, pend = {};
    var es = new EventSource("/dashboard/teams/stream"), seen = false;
    es.addEventListener("hello", function () { if (seen) refresh(MAP.all); seen = true; });  // a reconnect: whatever was missed is refetched
    es.addEventListener("ev", function (e) {
      var ev; try { ev = JSON.parse(e.data); } catch (x) { return; }
      pend[ev.kind === "resync" ? "all" : ev.kind] = true;
      if (timer) return;
      timer = setTimeout(function () { var k = Object.keys(pend); pend = {}; timer = null; k.forEach(function (kind) { if (MAP[kind]) refresh(MAP[kind]); }); }, 150);
    });
  }
  doc.body.addEventListener("htmx:afterSwap", function (e) { var t = e.target; if (t && t.id === "drows") { var c = $("[data-count]", t), n = $("#dcount"); if (n && c) n.textContent = c.getAttribute("data-count") + " Directives"; } if (t && t.id === "agent-groups") applyEveryone(); });

  // ---------------------------------------------------------------- team files: upload one file, refresh the list
  doc.addEventListener("change", function (e) {
    var inp = e.target; if (!inp || inp.type !== "file" || !inp.form || !inp.form.hasAttribute("data-upload")) return;
    var form = inp.form, f = inp.files && inp.files[0], err = $(".err", form); if (!f) return; err.textContent = "";
    if (f.size > 10 * 1024 * 1024) { err.textContent = "A file can be at most 10 MB."; inp.value = ""; return; }
    var fd = new FormData(); fd.append("file", f);
    fetch(form.getAttribute("data-upload"), { method: "POST", body: fd, headers: { "HX-Request": "true" }, credentials: "same-origin" })
      .then(function (r) { return r.text().then(function (t) { return [r.ok, t]; }); })
      .then(function (x) { inp.value = ""; if (x[0]) refresh("#files"); else err.textContent = errText(x[1]); })
      .catch(function () { err.textContent = "Upload failed."; });
  });

  // ---------------------------------------------------------------- Everyone filters (Agents tab)
  function applyEveryone() {
    var team = ($("#agent-team") || {}).value || "", kind = ($("#agent-kind") || {}).value || "";
    $$("#agent-groups .agent-card").forEach(function (c) {
      var ok = (!team || c.getAttribute("data-team") === team) && (!kind || c.getAttribute("data-kind") === kind);
      c.setAttribute("data-xf", ok ? "" : "1");
    });
    var q = $("#agent-q"); if (q) q.dispatchEvent(new Event("input"));
  }
  doc.addEventListener("change", function (e) { if (e.target.id === "agent-team" || e.target.id === "agent-kind") applyEveryone(); });
  doc.addEventListener("click", function (e) {
    var b = e.target.closest ? e.target.closest("[data-layout]") : null; if (!b) return;
    $$("[data-layout]").forEach(function (x) { x.classList.toggle("on", x === b); });
    var g = $("#agent-groups"); if (g) g.classList.toggle("as-table", b.getAttribute("data-layout") === "table");
  });

  // ---------------------------------------------------------------- New team wizard
  var MODELS = ["opus", "sonnet", "haiku"], EFFORTS = ["low", "medium", "high", "max"];
  function slugify(s) { return (s || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 31).replace(/^[^a-z]+/, ""); }
  function initWizard() {
    var f = $("#wiz"); if (!f || f.getAttribute("data-init")) return; f.setAttribute("data-init", "1");
    var tpls = {}; try { tpls = JSON.parse(f.getAttribute("data-templates") || "{}"); } catch (e) {}
    var step = 1, members = [], dragIdx = null;
    var name = f.elements.name, slug = f.elements.slug, dirpick = f.elements.dirpick, home = f.elements.home_dir, need = $("#need", f);
    function homeDir() { var base = dirpick.value, s = slug.value; return base.slice(-1) === "/" ? base + s : base; }
    function sync() { slug.value = slugify(name.value); $("[data-slug]", f).textContent = slug.value || "-"; $("[data-room]", f).textContent = slug.value ? "#team-" + slug.value : "#team-…"; home.value = slug.value ? homeDir() : ""; $("[data-dir]", f).textContent = home.value || "-"; var ex = $("[data-existing]", f); if (ex) ex.hidden = !(slug.value && dirpick.value && dirpick.value.slice(-1) !== "/"); }
    // directory choices come from the machine (names only); re-read when the host changes
    function loadDirs() {
      var host = (f.querySelector("input[name=host]:checked") || {}).value || "mini";
      fetch("/dashboard/agents/teams/dirs?host=" + encodeURIComponent(host), { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.text() : ""; })
        .then(function (t) {
          var opts = new DOMParser().parseFromString("<select>" + t + "</select>", "text/html").querySelectorAll("option");
          if (!opts.length) return;
          var keep = dirpick.value; dirpick.replaceChildren();
          Array.prototype.forEach.call(opts, function (o) { var n = el("option", "", o.textContent); n.value = o.value; dirpick.appendChild(n); });
          if (Array.prototype.some.call(dirpick.options, function (o) { return o.value === keep; })) dirpick.value = keep;
          sync(); gate();
        });
    }
    $$("input[name=host]", f).forEach(function (r) { r.addEventListener("change", loadDirs); }); loadDirs();
    name.addEventListener("input", function () { sync(); gate(); }); dirpick.addEventListener("change", function () { sync(); gate(); });
    function loadTpl(k) {
      members = (tpls[k] || []).map(function (m) { return { role_key: m[0], role_title: m[1], parent: m[2], model: m[3], effort: "high" }; }); drawBuilder();
    }
    function children(i) { return members.map(function (m, j) { return m.parent === i ? j : -1; }).filter(function (j) { return j >= 0; }); }
    function isDesc(a, b) { for (var p = members[b].parent; p != null; p = members[p].parent) { if (p === a) return true; } return false; }
    function removeAt(i) {
      var par = members[i].parent;
      members = members.filter(function (m, j) { return j !== i; }).map(function (m) { var p = m.parent; if (p === i) p = par; if (p != null && p > i) p -= 1; return Object.assign({}, m, { parent: p }); });
      if (par != null && par > i) par -= 1; drawBuilder();
    }
    function drawBuilder() {
      var b = $("#builder", f); b.replaceChildren();
      members.forEach(function (m, i) {
        var row = el("div", "bm"); row.draggable = true; row.setAttribute("data-i", i);
        var left = el("div", "r"), title = el("input"); title.value = m.role_title; title.maxLength = 40; title.setAttribute("aria-label", "Role title");
        title.addEventListener("input", function () { m.role_title = title.value; drawPreview(); gate(); }); left.appendChild(title);
        var chips = el("div", "r"); MODELS.forEach(function (x) { var c = el("button", "chipbtn" + (m.model === x ? " on" : ""), x); c.type = "button"; c.addEventListener("click", function () { m.model = x; drawBuilder(); }); chips.appendChild(c); });
        var ef = el("select"); EFFORTS.forEach(function (x) { var o = el("option", null, x); o.value = x; if (m.effort === x) o.selected = true; ef.appendChild(o); }); ef.setAttribute("aria-label", "Effort"); ef.addEventListener("change", function () { m.effort = ef.value; });
        chips.appendChild(ef); left.appendChild(chips); row.appendChild(left);
        var acts = el("div", "r"); var add = el("button", "chipbtn", "+ child"); add.type = "button"; add.addEventListener("click", function () { members.push({ role_key: "engineer", role_title: "Engineer", parent: i, model: "sonnet", effort: "high" }); drawBuilder(); });
        acts.appendChild(add);
        if (m.parent != null) { var rm = el("button", "chipbtn", "remove"); rm.type = "button"; rm.addEventListener("click", function () { removeAt(i); }); acts.appendChild(rm); } else acts.appendChild(el("span", "muted small", "lead"));
        row.appendChild(acts);
        var depth = 0; for (var p = m.parent; p != null; p = members[p].parent) depth++; row.style.marginLeft = (depth * 14) + "px";
        row.addEventListener("dragstart", function (e) { dragIdx = i; e.dataTransfer.setData("text/plain", String(i)); });
        row.addEventListener("dragover", function (e) { if (dragIdx != null && dragIdx !== i && m.parent !== undefined) { e.preventDefault(); row.classList.add("drag"); } });
        row.addEventListener("dragleave", function () { row.classList.remove("drag"); });
        row.addEventListener("drop", function (e) { e.preventDefault(); row.classList.remove("drag"); if (dragIdx != null && dragIdx !== i && members[dragIdx].parent != null && !isDesc(dragIdx, i)) { members[dragIdx].parent = i; drawBuilder(); } else if (dragIdx != null) toast("A member cannot move under itself, and the lead stays at the top."); dragIdx = null; });
        b.appendChild(row);
      });
      drawPreview(); gate();
    }
    function drawPreview() {
      var pv = $("#preview", f); pv.replaceChildren(); var org = el("div", "t-org"); org.appendChild(tree(members.length ? [0] : []));
      function tree(ids) { var ul = el("ul"); ids.forEach(function (i) { var li = el("li"), n = el("div", "t-node"); n.appendChild(el("b", null, members[i].role_title || "?")); n.appendChild(el("div", "mono-id", members[i].model)); li.appendChild(n); var k = children(i); if (k.length) li.appendChild(tree(k)); ul.appendChild(li); }); return ul; }
      pv.appendChild(org);
    }
    function problems() {
      var p = [];
      if (!slug.value || slug.value.length < 2) p.push("a name (2+ letters)");
      if (step >= 3 && !members.length) p.push("a lead"); if (members.some(function (m) { return !(m.role_title || "").trim(); })) p.push("a title for every role");
      return p;
    }
    function gate() { var p = problems(); need.textContent = p.length ? "Still needed: " + p.join(", ") : ""; $("[data-next]", f).disabled = p.length > 0 && step === 1; }
    function show(n) {
      step = Math.max(1, Math.min(5, n));
      $$("[data-pane]", f).forEach(function (s) { s.hidden = Number(s.getAttribute("data-pane")) !== step; });
      $$(".t-rail li", f).forEach(function (li) { var i = Number(li.getAttribute("data-step")); li.classList.toggle("on", i === step); li.classList.toggle("done", i < step); });
      $("[data-back]", f).hidden = step === 1; $("[data-next]", f).hidden = step === 5; $("[data-create]", f).hidden = step !== 5;
      if (step === 5) review(); gate();
    }
    function review() {
      var r = $("#review", f); r.replaceChildren(); var dl = el("dl");
      function row(k, v) { dl.appendChild(el("dt", null, k)); dl.appendChild(el("dd", null, v)); }
      row("Team", (name.value || slug.value) + " (" + slug.value + ")"); row("Host", (f.elements.host.value || "")); row("Directory", home.value); if (dirpick.value && dirpick.value.slice(-1) !== "/") row("Note", "This folder already has a project: the team setup adds a .agent-team folder and a marked section to its CLAUDE.md (your text is kept).");
      row("Agents", members.length + ": " + members.map(function (m) { return m.role_title + " (" + m.model + ")"; }).join(", "));
      row("Creates", members.length + " hub identities, charter files in " + home.value + "/.agent-team/, a team room, and a tmux session team-" + slug.value);
      r.appendChild(dl);
    }
    function serialize() {
      f.elements.members.value = JSON.stringify(members);
      var pol = {}; $$("select[name^=pol_]", f).forEach(function (s) { pol[s.name.slice(4)] = s.value; }); f.elements.policies.value = JSON.stringify(pol);
    }
    $("[data-next]", f).addEventListener("click", function () { if (problems().length && step === 1) { gate(); return; } show(step + 1); });
    $("[data-back]", f).addEventListener("click", function () { show(step - 1); });
    $$("[data-tpl]", f).forEach(function (b) { b.addEventListener("click", function () { loadTpl(b.getAttribute("data-tpl")); }); });
    $("[data-addroot]", f).addEventListener("click", function () { if (!members.length) members.push({ role_key: "lead", role_title: "Lead", parent: null, model: "opus", effort: "high" }); else members.push({ role_key: "engineer", role_title: "Engineer", parent: 0, model: "sonnet", effort: "high" }); drawBuilder(); });
    f.addEventListener("htmx:configRequest", function (e) { serialize(); if (e.detail.parameters) { e.detail.parameters.members = f.elements.members.value; e.detail.parameters.policies = f.elements.policies.value; } });  // htmx has already collected the form: put the built values into this request
    f.addEventListener("htmx:beforeRequest", function (e) { if (problems().length || !members.length) { e.preventDefault(); gate(); } });
    f.addEventListener("htmx:beforeSwap", function (e) {
      if (e.detail.xhr.status >= 400) { e.detail.shouldSwap = false; need.textContent = errText(e.detail.xhr.responseText); need.classList.add("err"); }
    });
    f.addEventListener("htmx:afterSwap", function (ev) { var pr = $("#prog"); if (pr) { $(".dr-foot", f).hidden = true; $(".t-rail", f).hidden = true; watchRun(pr); } });
    loadTpl("lead2"); sync(); show(1);
  }
  function watchRun(pr) {
    var id = pr.getAttribute("data-run"), steps = $$(".t-steps li", pr);
    var es = new EventSource("/dashboard/agents/teams/runs/" + encodeURIComponent(id) + "/stream");
    es.addEventListener("run", function (e) {
      var run; try { run = JSON.parse(e.data); } catch (x) { return; } if (!run) { es.close(); return; }
      run.steps.forEach(function (s, i) { if (steps[i]) { steps[i].setAttribute("data-state", s.state); $("em", steps[i]).textContent = s.detail || ""; } });
      var failed = run.steps.find(function (s) { return s.state === "failed"; });
      if (failed) { es.close(); var er = $("#prog-err"); er.hidden = false; er.textContent = "Failed at: " + failed.step + (failed.detail ? " (" + failed.detail + ")" : ""); $("#prog-retry").hidden = false; }
      else if (run.i >= run.steps.length) { es.close(); $("#prog-open").hidden = false; refresh("#teams-region"); }
    });
    es.onerror = function () { es.close(); };
  }

  // ---------------------------------------------------------------- New Directive
  function initDirective() {
    var f = $("#dform"); if (!f || f.getAttribute("data-init")) return; f.setAttribute("data-init", "1");
    var need = $("#need", f), btn = $("[data-create]", f), err = $("#dform-err", f);
    function scope() { return (f.querySelector("input[name=scope]:checked") || {}).value || "people"; }
    function check() {
      var s = scope(), miss = [];
      $$("[data-assign]", f).forEach(function (fs) { fs.hidden = fs.getAttribute("data-assign") !== s; $$("input", fs).forEach(function (i) { i.disabled = fs.hidden; }); });
      if (!f.elements.title.value.trim()) miss.push("a title"); if (!f.elements.done.value.trim()) miss.push("a definition of done");
      if (!$$("[data-assign=" + s + "] input:checked", f).length) miss.push(s === "team" ? "a team" : "someone to assign it to");
      need.textContent = miss.length ? "Still needed: " + miss.join(", ") : "Ready to create"; btn.disabled = miss.length > 0;
    }
    f.addEventListener("input", check); f.addEventListener("change", function (e) { if (e.target.name === "scope") { $$("[data-assign] input", f).forEach(function (i) { i.checked = false; }); } check(); });
    var drop = $("[data-drop]", f);
    if (drop) {
      var pick = el("input"); pick.type = "file"; pick.multiple = true; pick.hidden = true; drop.appendChild(pick);
      function names(files) { var l = $(".fl", drop) || drop.appendChild(el("span", "muted small fl")); l.textContent = Array.prototype.map.call(files, function (x) { return x.name; }).join(", ") + " (files belong to the team: upload them on its team page)"; }
      drop.addEventListener("click", function () { pick.click(); }); pick.addEventListener("change", function () { names(pick.files); });
      drop.addEventListener("dragover", function (e) { e.preventDefault(); drop.classList.add("over"); }); drop.addEventListener("dragleave", function () { drop.classList.remove("over"); });
      drop.addEventListener("drop", function (e) { e.preventDefault(); drop.classList.remove("over"); names(e.dataTransfer.files); });
    }
    f.addEventListener("htmx:beforeRequest", function () {  // optimistic: show the row at once, roll it back if the hub refuses
      err.hidden = true; var rows = $("#drows"); if (rows) { var ph = el("div", "t-card drow pending", f.elements.title.value + " (creating…)"); ph.id = "opt-row"; rows.insertBefore(ph, rows.firstChild); }
    });
    f.addEventListener("htmx:beforeSwap", function (e) {
      e.detail.shouldSwap = false; var xhr = e.detail.xhr, opt = $("#opt-row");
      if (xhr.status >= 400) { if (opt) opt.remove(); err.hidden = false; err.textContent = errText(xhr.responseText); return; }
      closeDrawer(); toast("Directive created"); refresh("#drows,#health,#tdirs,#stats");
    });
    check();
  }

  // ---------------------------------------------------------------- Team pipeline: drag, keyboard, optimistic moves with rollback
  var STAGES = ["backlog", "in_progress", "blocked", "review", "complete"];
  var LABEL = { backlog: "Backlog", in_progress: "In progress", blocked: "Blocked", review: "Review", complete: "Complete" };
  var board = function () { return $(".t-board"); };
  function counts() { $$(".t-board .col").forEach(function (c) { $(".n", c).textContent = $$(".tcard", c).length; var none = $(".none", c), has = $$(".tcard", c).length; if (none) none.hidden = has > 0; }); }
  function moveCard(card, stage, extra) {
    var tid = (board() || {}).getAttribute("data-team") || (($("[data-team]") || {}).getAttribute && $("[data-team]").getAttribute("data-team"));
    var from = card.getAttribute("data-stage"), fromBox = card.parentNode, next = card.nextSibling;
    var dest = $('.col[data-stage="' + stage + '"] .cards', board()); if (!dest) return;
    dest.appendChild(card); card.setAttribute("data-stage", stage); card.classList.add("pending"); counts();   // optimistic
    var fields = Object.assign({ stage: stage }, extra || {});
    post("/dashboard/work/teams/" + encodeURIComponent(tid) + "/tasks/" + encodeURIComponent(card.getAttribute("data-task")) + "/move", fields)
      .then(function (r) { return r.text().then(function (t) { return [r.ok, t]; }); })
      .then(function (x) {
        card.classList.remove("pending");
        if (!x[0]) { rollback(x[1]); return; }
        refresh("#pipeline,#stats,#tdirs,#team-needs");
      }).catch(function () { rollback("request failed"); });
    function rollback(msg) { fromBox.insertBefore(card, next); card.setAttribute("data-stage", from); card.classList.remove("pending"); card.classList.add("rollback"); setTimeout(function () { card.classList.remove("rollback"); }, 400); counts(); toast(errText(msg) || "that move was refused"); }
  }
  function askBlock(card) {
    var dlg = $("#blockdlg"); if (!dlg) return; dlg.hidden = false; var f = $("form", dlg), r = f.elements.reason; r.value = ""; r.focus();
    f.onsubmit = function (e) { e.preventDefault(); var on = f.elements.on.value.split(":"); dlg.hidden = true; moveCard(card, "blocked", { on_kind: on[0], on_id: on.slice(1).join(":"), reason: r.value }); };
    $("[data-cancel]", dlg).onclick = function () { dlg.hidden = true; };
  }
  // keep keyboard focus on the moved card across the #pipeline re-render, and trap Tab inside the blocked dialog
  doc.body.addEventListener("htmx:afterSwap", function (e) {
    if (e.target && e.target.id === "pipeline" && lastMoved && Date.now() - lastMovedAt < 4000) { var c = $('.tcard[data-task="' + CSS.escape(lastMoved) + '"]'); if (c) c.focus(); }
  });
  doc.addEventListener("keydown", function (e) {
    var dlg = $("#blockdlg"); if (e.key !== "Tab" || !dlg || dlg.hidden) return;
    var f = $$("input,select,button,textarea", dlg).filter(function (x) { return !x.disabled; });
    if (!f.length) return; var first = f[0], last = f[f.length - 1];
    if (e.shiftKey && doc.activeElement === first) { e.preventDefault(); last.focus(); } else if (!e.shiftKey && doc.activeElement === last) { e.preventDefault(); first.focus(); }
  });
  function requestMove(card, stage) {
    lastMoved = card.getAttribute("data-task") || ""; lastMovedAt = Date.now();
    var allowed = (card.getAttribute("data-moves") || "").split(",");
    if (allowed.indexOf(stage) < 0) { toast("A task in " + LABEL[card.getAttribute("data-stage")] + " cannot move to " + LABEL[stage] + "."); return; }
    if (stage === "blocked") askBlock(card); else moveCard(card, stage);
  }
  doc.addEventListener("dragstart", function (e) { var c = e.target.closest ? e.target.closest(".tcard") : null; if (!c) return; c.classList.add("dragging"); e.dataTransfer.setData("text/plain", c.getAttribute("data-task")); e.dataTransfer.effectAllowed = "move"; });
  doc.addEventListener("dragend", function (e) { var c = e.target.closest ? e.target.closest(".tcard") : null; if (c) c.classList.remove("dragging"); $$(".col.over").forEach(function (x) { x.classList.remove("over"); }); });
  doc.addEventListener("dragover", function (e) { var col = e.target.closest ? e.target.closest(".t-board .col") : null; if (col) { e.preventDefault(); $$(".col.over").forEach(function (x) { if (x !== col) x.classList.remove("over"); }); col.classList.add("over"); } });
  doc.addEventListener("drop", function (e) {
    var col = e.target.closest ? e.target.closest(".t-board .col") : null; if (!col) return; e.preventDefault(); col.classList.remove("over");
    var id = e.dataTransfer.getData("text/plain"), card = $('.tcard[data-task="' + CSS.escape(id) + '"]'); if (card && card.getAttribute("data-stage") !== col.getAttribute("data-stage")) requestMove(card, col.getAttribute("data-stage"));
  });
  doc.addEventListener("keydown", function (e) {
    var c = e.target.closest ? e.target.closest(".tcard") : null; if (!c || (e.key !== "ArrowLeft" && e.key !== "ArrowRight")) return;
    e.preventDefault(); var i = STAGES.indexOf(c.getAttribute("data-stage")), dir = e.key === "ArrowRight" ? 1 : -1, allowed = (c.getAttribute("data-moves") || "").split(",");
    for (var j = i + dir; j >= 0 && j < STAGES.length; j += dir) { if (allowed.indexOf(STAGES[j]) >= 0 && (STAGES[j] !== "blocked" || e.shiftKey)) { requestMove(c, STAGES[j]); c.focus(); return; } }
    toast("No stage to move to in that direction.");
  });
  doc.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target : null; if (!t) return;
    var w = t.closest("[data-who]"); if (w) { var pw = document.getElementById("pipe-who"); if (pw) pw.value = w.getAttribute("data-who") || ""; refresh("#pipeline"); return; }
    if (t.closest("[data-addtask]")) { var f = $(".t-addtask"); if (f) { f.hidden = !f.hidden; if (!f.hidden) $("input", f).focus(); } return; }
    if (t.closest("[data-expand]")) { var b = board(); if (b) b.classList.toggle("expanded"); return; }
    var sd = t.closest(".showdone"); if (sd) { var cc = $(".col.s-complete .cards"); if (cc) { cc.classList.toggle("collapsed"); sd.textContent = cc.classList.contains("collapsed") ? sd.textContent.replace("Hide", "Show") : sd.textContent.replace("Show", "Hide"); } }
  });
  doc.body.addEventListener("htmx:afterRequest", function (e) {
    var f = e.target; if (f && f.classList && f.classList.contains("t-addtask")) { var ok = e.detail.successful; if (ok) { f.reset(); f.hidden = true; refresh("#pipeline,#stats"); } else { $(".err", f).textContent = errText(e.detail.xhr.responseText); } }
  });
  doc.body.addEventListener("htmx:beforeSwap", function (e) { var t = e.target; if (t && t.id === "disc" && e.detail.xhr.status >= 400) { e.detail.shouldSwap = false; toast(errText(e.detail.xhr.responseText)); } });
  if (location.hash.indexOf("#task-") === 0) { doc.body.addEventListener("htmx:afterSwap", function once(e) { if (e.target.id !== "pipeline") return; var c = $('.tcard[data-task="' + CSS.escape(location.hash.slice(6)) + '"]'); if (c) { c.focus(); c.scrollIntoView({ block: "center" }); } doc.body.removeEventListener("htmx:afterSwap", once); }); }
})();
