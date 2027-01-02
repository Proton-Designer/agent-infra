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
    setTimeout(function () { drawer.hidden = true; drawer.classList.remove("wide"); if (scrim) scrim.hidden = true; drawer.replaceChildren(); }, 240);
  }
  // TEAM-MEMBERS-UI: the "⋯" menu of a hierarchy node. Its items are drawer links, so the click handler below opens them.
  var nodeMenu = null, menuButton = null;
  function closeNodeMenu(back) { if (!nodeMenu) return; nodeMenu.remove(); nodeMenu = null; if (back && menuButton && doc.contains(menuButton)) menuButton.focus(); }
  function openNodeMenu(b) {
    closeNodeMenu(); menuButton = b;
    var base = b.getAttribute("data-members"), q = "?node=" + encodeURIComponent(b.getAttribute("data-node-menu")), lead = !!b.getAttribute("data-lead");
    nodeMenu = el("div", "t-menu"); nodeMenu.setAttribute("role", "menu"); nodeMenu.setAttribute("data-qa", "member-menu-list");
    [["Add below", base + q + "&mode=below", ""],
     ["Add beside", base + q + "&mode=beside", lead ? "The lead has no one beside it" : ""],
     ["Add above", base + q + "&mode=above", lead ? "The lead stays at the top" : ""],
     ["Edit", base + q + "&mode=edit", ""],
     ["Remove…", base + "/remove" + q, lead ? "The lead cannot be removed" : ""]].forEach(function (it) {
      var i = el("button", null, it[0]); i.type = "button"; i.setAttribute("role", "menuitem");
      if (it[2]) { i.disabled = true; i.title = it[2]; i.appendChild(el("small", null, it[2])); } else i.setAttribute("data-drawer", it[1]);
      nodeMenu.appendChild(i);
    });
    doc.body.appendChild(nodeMenu);
    var r = b.getBoundingClientRect(), w = nodeMenu.offsetWidth;
    nodeMenu.style.top = (r.bottom + window.scrollY + 4) + "px";
    nodeMenu.style.left = Math.max(8, Math.min(r.right - w, doc.documentElement.clientWidth - w - 8)) + window.scrollX + "px";
    var first = $("button:not([disabled])", nodeMenu); if (first) first.focus();
  }
  try {
    var kept = sessionStorage.getItem("t.note"); if (kept) { sessionStorage.removeItem("t.note"); toast(kept); }
    var moved = sessionStorage.getItem("t.open");
    if (moved) {  // the task's new card: its panel is opened again, in the drawer where the page has one
      sessionStorage.removeItem("t.open");
      setTimeout(function () {
        if (drawer) openDrawer("/dashboard/work/loose/" + encodeURIComponent(moved));
        else openTask("/dashboard/work/tasks/" + encodeURIComponent(moved));
      }, 0);
    }
  } catch (no) { /* private mode */ }
  // PIPELINE-TRUTH E: the task popup's Reassign; the page is drawn again with the new owner
  doc.addEventListener("submit", function (e) {
    var form = e.target.closest ? e.target.closest("form[data-reassign]") : null;
    if (!form) return;
    e.preventDefault();
    var err = $(".err", form); err.hidden = true;
    post(form.getAttribute("action"), new FormData(form)).then(function (r) { return r.text().then(function (h) { return [r.ok, h]; }); }).then(function (x) {
      if (!x[0]) { err.textContent = errText(x[1]); err.hidden = false; return; }
      try {
        var got = JSON.parse(x[1]);
        if (got.note) sessionStorage.setItem("t.note", got.note);
        if (got.moved_to) sessionStorage.setItem("t.open", got.moved_to);
      } catch (no) { /* no note */ }
      location.reload();
    }).catch(function () { err.textContent = "The request did not reach the hub. Try again."; err.hidden = false; });
  });
  doc.addEventListener("submit", function (e) {
    var form = e.target.closest ? e.target.closest("form[data-member]") : null;
    if (!form) return;
    e.preventDefault();
    var go = $("[type=submit]", form), err = $(".err", form);
    function failed(m) { err.textContent = m; err.hidden = false; go.disabled = false; }
    go.disabled = true; err.hidden = true;
    post(form.getAttribute("action"), new FormData(form)).then(function (r) { return r.text().then(function (h) { return [r.ok, h]; }); }).then(function (x) {
      if (!x[0]) { failed(errText(x[1])); refresh("#hier"); return; }
      if ($("[data-added]")) { location.reload(); return; }   // Activity's list of added members is drawn with the page
      closeDrawer(); refresh("#hier,#team-controls");
    }).catch(function () { failed("The request did not reach the hub. Try again."); });
  });
  doc.addEventListener("click", function (e) {
    var more = e.target.closest ? e.target.closest("[data-node-menu]") : null;
    if (more) { e.preventDefault(); e.stopImmediatePropagation(); openNodeMenu(more); return; }
    closeNodeMenu();
  });
  doc.addEventListener("keydown", function (e) { if (e.key === "Escape") closeNodeMenu(true); });
  doc.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target.closest("[data-drawer]") : null;
    if (t) { e.preventDefault(); openDrawer(t.getAttribute("data-drawer")); return; }
    if (e.target.closest && (e.target.closest("[data-close]") || e.target === scrim)) { closeDrawer(); return; }
    var p = e.target.closest ? e.target.closest("[data-post]") : null;
    if (p && !p.disabled) teamAction(p);
  });
  // Start / Stop / Pause / Resume: answered on screen at the click, then the controls follow the run (server-rendered, they poll)
  function teamAction(p) {
    var box = $("#team-controls"), label = p.textContent, buttons = box ? $$("[data-post]", box) : [p];
    buttons.forEach(function (b) { b.disabled = true; });
    p.textContent = p.getAttribute("data-busy") || label; p.setAttribute("aria-busy", "true");
    function failed(message) {
      function say() { var now = $("#team-controls"); if (!now) { toast(message); return; } var m = el("p", "err t-ctlerr", message); m.setAttribute("role", "alert"); now.appendChild(m); }
      function restore() { buttons.forEach(function (b) { b.disabled = false; }); p.textContent = label; p.removeAttribute("aria-busy"); say(); }
      if (!window.htmx || !box) { restore(); return; }
      htmx.ajax("GET", box.getAttribute("hx-get"), { target: "#team-controls", swap: "outerHTML" }).then(function () { if (doc.contains(p)) restore(); else say(); }, restore);   // what is true now, then the reason
    }
    post(p.getAttribute("data-post")).then(function (r) { return r.text().then(function (h) { return [r.ok, h]; }); }).then(function (x) {
      if (!x[0]) { failed(errText(x[1])); return; }
      var now = $("#team-controls"); if (now) { now.outerHTML = x[1]; if (window.htmx) htmx.process($("#team-controls")); }
      if (p.hasAttribute("data-closes")) closeDrawer();   // a member's own button: the answer is the team's controls
      refresh("#hier,#tagents,#stats");
    }).catch(function () { failed("The request did not reach the hub. Try again."); });
  }
  // Archive / Delete: the button of a delete opens only once the team's name is typed (the server checks it again)
  doc.addEventListener("input", function (e) {
    var want = e.target.getAttribute && e.target.getAttribute("data-match");
    if (want != null) $("[type=submit]", e.target.form).disabled = e.target.value.trim() !== want.trim();
  });
  doc.addEventListener("submit", function (e) {
    var form = e.target.closest ? e.target.closest("form[data-remove]") : null;
    if (!form) return;
    e.preventDefault();
    var go = $("[type=submit]", form), err = $(".err", form), data = new FormData(form);
    go.disabled = true; err.hidden = true;
    function failed(m) { err.textContent = m; err.hidden = false; go.disabled = false; refresh("#team-controls"); }
    post(form.getAttribute("action"), data).then(function (r) { return r.text().then(function (h) { return [r.ok, h]; }); }).then(function (x) {
      if (!x[0]) { failed(errText(x[1])); return; }
      closeDrawer();
      var now = $("#team-controls"); if (now) { now.outerHTML = x[1]; if (window.htmx) htmx.process($("#team-controls")); }
      refresh("#hier,#tagents,#stats");
    }).catch(function () { failed("The request did not reach the hub. Try again."); });
  });
  // TASK-210: answer / accept / send back / pause / cancel / edit inside the directive drawer; the drawer reloads with the new state
  doc.addEventListener("submit", function (e) {
    var form = e.target.closest ? e.target.closest("form[data-dact]") : null;
    if (!form) return;
    e.preventDefault();
    var data = new FormData(form), by = e.submitter, url = form.getAttribute("action");
    if (by && by.name) data.set(by.name, by.value);
    post(url, data).then(function (r) { return r.text().then(function (h) { return [r.ok, h]; }); }).then(function (x) {
      if (!x[0]) { toast(errText(x[1])); return; }
      openDrawer(url.slice(0, url.lastIndexOf("/")));
      refresh("#drows");
    }).catch(function () { toast("request failed"); });
  });
  doc.addEventListener("keydown", function (e) {
    if (e.key === "Escape") { closeDrawer(); var m = $("#blockdlg"); if (m) m.hidden = true; }
    if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches(".t-node[data-drawer]")) { e.preventDefault(); openDrawer(e.target.getAttribute("data-drawer")); }
  });

  // ---------------------------------------------------------------- task popup (TASK-195): a centered <dialog>, server-rendered partial
  var tpOpener = null, tpTask = "", tpUrl = "", tpWhat = "task", tpPending = false;
  function taskDlg() {
    var d = $("#t-taskdlg"); if (d) return d;
    d = doc.createElement("dialog"); d.id = "t-taskdlg"; d.className = "t-taskdlg t-card"; d.setAttribute("aria-labelledby", "tp-title"); d.setAttribute("data-agent-host", "");
    d.addEventListener("click", function (e) { if (e.target === d) closeTask(); });   // the backdrop is the dialog box itself
    // Esc closes natively. Chromium delivers "close" with the NEXT ANIMATION FRAME, so it can arrive after the next card was
    // already opened: only a dialog that is still closed, with nothing loading, is finished (TASK-207: the late event emptied it).
    d.addEventListener("close", function () { if (!d.open && !tpLoading) finishTask(); });
    doc.body.appendChild(d); return d;
  }
  function finishTask() {   // idempotent: runs once per open, whichever of the close paths comes first
    var d = $("#t-taskdlg"); if (!d || !tpPending) return; tpPending = false;
    var o = tpOpener; tpOpener = null; d.replaceChildren();
    if (!o || !doc.contains(o)) o = tpTask ? $('.tcard[data-task="' + CSS.escape(tpTask) + '"]') : (tpUrl ? $('[data-task-popup="' + CSS.escape(tpUrl) + '"]') : null);   // the board or the agent grid may have re-rendered meanwhile
    if (o && o.focus) o.focus();
  }
  function closeTask() { var d = $("#t-taskdlg"); if (d && d.open) d.close(); finishTask(); }
  var tpLoading = false, tpErr = null;
  function onTaskError(e) { if (tpLoading) tpErr = (e.detail && e.detail.xhr && e.detail.xhr.status) || 0; }   // htmx never swaps a 4xx/5xx or a network failure
  doc.addEventListener("htmx:responseError", onTaskError); doc.addEventListener("htmx:sendError", onTaskError);
  var POPUP_TEXT = { task: ["Task not found", "Could not load the task", "It may have been removed, or it is not in this team any more."], agent: ["Agent not found", "Could not load the agent", "It may have been revoked or removed."] };
  function showTaskError(d, status) {   // TASK-195b: a clear message instead of an empty dialog (the task was deleted, or is not visible to you)
    var words = POPUP_TEXT[tpWhat] || POPUP_TEXT.task, h = el("header", "dr-head"), t = el("h3", null, status === 404 ? words[0] : words[1]), x = el("button", "t-x", "\u00d7");
    t.id = "tp-title"; x.type = "button"; x.setAttribute("aria-label", "Close"); x.setAttribute("data-tp-close", ""); h.appendChild(t); h.appendChild(x);
    var b = el("div", "dr-body tp-body"); b.appendChild(el("p", "muted", status === 404 ? words[2] : "The hub did not answer. Close this and try again."));
    d.replaceChildren(h, b); if (!d.open) d.showModal();
  }
  function openTask(url, from) {
    if (!window.htmx) return; var d = taskDlg();
    tpPending = true; tpOpener = from || doc.activeElement; tpTask = from && from.getAttribute ? (from.getAttribute("data-task") || "") : "";
    tpUrl = url; tpWhat = (from && from.getAttribute && from.getAttribute("data-popup-what")) || "task";
    tpLoading = true; tpErr = null; d.replaceChildren();
    function done() { tpLoading = false; if (tpErr !== null) showTaskError(d, tpErr); else if (!d.open) d.showModal(); }
    htmx.ajax("GET", url, { target: "#t-taskdlg", swap: "innerHTML" }).then(done, function () { tpErr = tpErr === null ? 0 : tpErr; done(); });
  }
  doc.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target : null; if (!t) return;
    if (t.closest("[data-tp-close]")) closeTask();
    var dp = t.closest("[data-dpanel]");  // DIRECTIVE-BUTTONS: Cancel / Edit open their form full width below the button row
    if (dp) {
      var box = dp.closest("section"), id = dp.getAttribute("data-dpanel");
      $$(".dpanel", box).forEach(function (p) { p.hidden = !(p.id === id && p.hidden); });
      $$("[data-dpanel]", box).forEach(function (b) { var p = doc.getElementById(b.getAttribute("data-dpanel")); b.setAttribute("aria-expanded", p && !p.hidden ? "true" : "false"); });
      return;
    }
    var c = t.closest("[data-task-popup]"); if (!c) return;
    if (t.closest("a,button,input,select,textarea") && !t.closest("button[data-task-popup]")) return;
    openTask(c.getAttribute("data-task-popup"), c);
  });
  doc.addEventListener("keydown", function (e) {
    if (e.key !== "Enter" || e.target !== (e.target.closest && e.target.closest(".tcard[data-task-popup]"))) return;
    e.preventDefault(); openTask(e.target.getAttribute("data-task-popup"), e.target);
  });

  // ---------------------------------------------------------------- live regions (SSE, no polling)
  var MAP = { all: "#hm-brief-region,#hm-cards-region,#hm-reply,#pipeline,#stats,#tdirs,#tagents,#team-needs,#health,#drows,#teams-region,#hier,#team-controls,#files", task: "#hm-brief-region,#hm-cards-region,#hm-reply,#pipeline,#stats,#tdirs,#tagents,#team-needs,#health", directive: "#hm-brief-region,#hm-cards-region,#hm-reply,#drows,#health,#tdirs,#stats", team: "#hm-brief-region,#hm-cards-region,#hm-reply,#teams-region,#hier,#health,#tagents,#stats,#team-controls", discussion: "" };  // the Messages panel is live through its own stream (team-messages.js): a re-render would eat the composer
  if (window.Live && $$(".hx-region").length) {
    var timer = null, pend = {};
    var seen = false;
    window.Live.stream("/dashboard/teams/stream", {
    hello: function () { if (seen) refresh(MAP.all); seen = true; },  // a reconnect: whatever was missed is refetched
    ev: function (e) {
      var ev; try { ev = JSON.parse(e.data); } catch (x) { return; }
      pend[ev.kind === "resync" ? "all" : ev.kind] = true;
      if (timer) return;
      timer = setTimeout(function () { var k = Object.keys(pend); pend = {}; timer = null; k.forEach(function (kind) { if (MAP[kind]) refresh(MAP[kind]); }); }, 150);
    } });
  }
  doc.body.addEventListener("htmx:afterSwap", function (e) { var t = e.target; if (t && t.id === "drows") { var c = $("[data-count]", t), n = $("#dcount"); if (n && c) n.textContent = c.getAttribute("data-count") + " Projects"; } if (t && t.id === "agent-groups") applyEveryone(); });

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

  // ---------------------------------------------------------------- team page hierarchy map (same layout as the wizard)
  function drawOrgMaps() {
    var TT = window.TeamsTree; if (!TT) return;
    $$(".t-org[data-tree]").forEach(function (box) {
      var data; try { data = JSON.parse(box.getAttribute("data-tree")); } catch (e) { return; }
      if (!data.length) return;
      var long = data.some(function (m) { return (m.role_title || "").length > 14; });  // a long name gets up to three lines
      var map = $(".t-map", box) || box.appendChild(el("div", "t-map")), size = { w: long ? 220 : 190, h: long ? 100 : 66, gx: 18, gy: 40 };
      function paint() {
        var L = TT.layout(data, size), avail = box.clientWidth - 16;
        function node(d, m) {
          d.classList.add("t-node", "s-" + m.status); d.tabIndex = 0; d.setAttribute("role", "button"); d.setAttribute("data-agent", m.id); d.setAttribute("data-drawer", m.url);
          d.setAttribute("aria-label", m.title + " " + m.id);
          d.setAttribute("title", m.id);
          var r = el("div", "row"); r.appendChild(el("i", "t-dot s-" + m.status)); r.appendChild(el("b", null, m.role_title)); r.appendChild(el("span", "t-chip m-" + m.model, m.model)); d.appendChild(r);
          d.appendChild(el("div", "mono-id", m.title + " · " + m.id));
          var more = el("button", "t-more", "⋯"); more.type = "button"; more.setAttribute("data-node-menu", m.id);
          more.setAttribute("data-members", box.getAttribute("data-members") || ""); if (m.lead) more.setAttribute("data-lead", "1");
          more.setAttribute("aria-label", "Add, edit or remove: " + m.role_title); more.setAttribute("aria-haspopup", "menu"); more.setAttribute("data-qa", "member-menu");
          d.appendChild(more);
        }
        if (avail < 560) {  // a phone: one box a row, set in by who reports to whom, so that no name is cut
          var col = el("div", "tt-col");
          TT.dfs(data).forEach(function (n) { var m = data[n.i], d = el("div", "tt-node m-" + m.model + " lv" + Math.min(n.depth, 4)); node(d, m); col.appendChild(d); });
          map.replaceChildren(col);
          return;
        }
        TT.draw(map, data, { size: size, scale: TT.fitScale(L, avail, 0, 0.6), node: node });
      }
      box.classList.add("drawn"); paint();
      if (window.ResizeObserver && !box.__ro) { box.__ro = new ResizeObserver(function () { paint(); }); box.__ro.observe(box); }
    });
  }
  drawOrgMaps(); doc.body.addEventListener("htmx:afterSwap", drawOrgMaps);

  // ---------------------------------------------------------------- New team wizard
  var MODELS = ["fable", "opus", "sonnet", "haiku"], EFFORTS = ["low", "medium", "high", "max"];
  function slugify(s) { return (s || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 31).replace(/^[^a-z]+/, ""); }
  function initWizard() {
    var f = $("#wiz"); if (!f || f.getAttribute("data-init")) return; f.setAttribute("data-init", "1");
    var tpls = {}; try { tpls = JSON.parse(f.getAttribute("data-templates") || "{}"); } catch (e) {}
    var step = 1, members = [];
    var name = f.elements.name, slug = f.elements.slug, dirpick = f.elements.dirpick, home = f.elements.home_dir, need = $("#need", f);
    function homeDir() { var base = dirpick.value, s = slug.value; return base.slice(-1) === "/" ? base + s : base; }
    function sync() { slug.value = slugify(name.value); $("[data-slug]", f).textContent = slug.value || "-"; $("[data-room]", f).textContent = slug.value ? "#team-" + slug.value : "#team-…"; home.value = slug.value ? homeDir() : ""; $("[data-dir]", f).textContent = home.value || "-"; var ex = $("[data-existing]", f); if (ex) ex.hidden = !(slug.value && dirpick.value && dirpick.value.slice(-1) !== "/"); }
    // directory choices come from the machine (names only); re-read when the host changes
    function loadDirs() {
      var host = (f.querySelector("input[name=host]:checked") || {}).value || "";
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
    name.addEventListener("input", function () { sync(); gate(); }); ["purpose", "first_job", "first_done"].forEach(function (k) { f.elements[k].addEventListener("input", function () { gate(); }); }); dirpick.addEventListener("change", function () { sync(); gate(); });
    // ---- hierarchy (TASK-161): levels (default) and the org-chart editor. Everything is drawn by TeamsTree.layout from the parent links.
    var TT = window.TeamsTree; if (Number(f.getAttribute("data-max")) > 1) TT.MAX_MEMBERS = Number(f.getAttribute("data-max"));
    var lv = Object.assign({}, TT.LEVELS_DEFAULT), sel = null, fine = false, zoom = 1, fitMode = true;
    function idx(k) { for (var i = 0; i < members.length; i++) if (members[i].key === k) return i; return -1; }
    var drawTree = TT.draw, fitScale = TT.fitScale;
    function compactNode(d, m) { d.appendChild(el("b", null, m.role_title || "?")); }
    function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }
    function drawSimple() {
      var custom = !lv, cap = $("[data-cap]", f);
      $$("[data-seg]", f).forEach(function (s) {
        var k = s.getAttribute("data-seg"), v = lv ? lv[k === "lead" ? "leadModel" : k + "Model"] : null;
        $$("button", s).forEach(function (b) { var on = b.getAttribute("data-v") === v; b.classList.toggle("on", on); b.setAttribute("aria-pressed", on ? "true" : "false"); });
      });
      if (lv) $$("[data-step-of]", f).forEach(function (s) {
        var k = s.getAttribute("data-step-of"), max = k === "managers" ? 6 : 8, v = lv[k], bs = $$("button", s);
        $("output", s).textContent = v;
        bs[0].disabled = v <= 0; bs[1].disabled = v >= max || TT.size(Object.assign({}, lv, (function () { var o = {}; o[k] = v + 1; return o; })())) > TT.MAX_MEMBERS;
      });
      $$(".lv-card", f).forEach(function (c) { if (!c.classList.contains("lv-prev")) c.hidden = custom; });
      $(".lv-presets", f).hidden = false; $("[data-custom]", f).hidden = !custom;
      var flat = lv && lv.managers === 0;
      $("[data-eng-title]", f).textContent = flat ? "Engineers" : "Engineers per manager";
      $("[data-eng-hint]", f).textContent = flat ? "Report to the lead. Do the hands-on work." : "Do the hands-on work.";
      if (cap) { cap.textContent = "A team has at most " + TT.MAX_MEMBERS + " agents."; cap.hidden = !(lv && TT.size(lv) >= TT.MAX_MEMBERS); }
      var c = TT.counts(members);
      $("[data-prev-title]", f).textContent = "Preview · " + plural(c.total, "agent");
      var pv = $("#preview", f), avail = pv.clientWidth - 12, size = { w: 104, h: 30, gx: 8, gy: 22 }, pm = members, full = TT.layout(members, size);
      if (avail > 0 && full.width > avail / 0.6 && lv && lv.managers > 0 && lv.engineers > 0) {  // collapse each manager's engineers into one box
        pm = [members[0]]; size = { w: 92, h: 30, gx: 6, gy: 22 };
        for (var mi = 1; mi <= lv.managers; mi++) pm.push(members[mi]);
        for (var mj = 1; mj <= lv.managers; mj++) pm.push({ key: "g" + mj, role_key: "engineer", role_title: lv.engineers + (lv.engineers === 1 ? " engineer" : " engineers"), parent: mj, model: lv.engineerModel, effort: "high" });
      }
      drawTree(pv, pm, { size: size, scale: fitScale(TT.layout(pm, size), avail, 0), node: compactNode });
    }
    function applyLevels() { members = TT.fromLevels(lv); sel = null; drawSimple(); gate(); }
    function setMembers(ms, structural) { members = ms; if (structural) fitMode = true; drawSimple(); if (fine) drawFine(); gate(); }
    // ---- the org-chart editor
    var wide = function (on) { var d = f.closest(".t-drawer"); if (d) d.classList.toggle("wide", on); };
    function openFine() {
      fine = true; if (sel == null || idx(sel) < 0) sel = members[0].key;
      $("[data-simple]", f).hidden = true; $("[data-fine]", f).hidden = false; wide(true); fitMode = true; drawFine();
      setTimeout(function () { if (fine && fitMode) drawFine(); }, 300);  // again once the drawer has finished widening
    }
    function closeFine() {
      fine = false; lv = TT.toLevels(members); wide(false);
      $("[data-fine]", f).hidden = true; $("[data-simple]", f).hidden = false; drawSimple();
      setTimeout(function () { if (!fine) drawSimple(); }, 300);  // again once the drawer has narrowed
    }
    function selectKey(k) { sel = k; drawFine(); }
    function drawFine() {
      var cv = $("#orgcanvas", f), i0 = idx(sel);
      if (i0 < 0) { sel = members[0].key; i0 = 0; }
      var dragKey = null;
      var esz = { w: 166, h: 68, gx: 20, gy: 46 };
      if (fitMode) { zoom = fitScale(TT.layout(members, esz), cv.clientWidth - 56, cv.clientHeight - 64, 0.5); }  // a very wide team scrolls rather than shrinking to specks
      var zl = $("[data-zoom-level]", f); if (zl) zl.textContent = Math.round(zoom * 100) + "%";
      var nodes = drawTree(cv, members, { size: esz, scale: zoom, node: function (d, m, i) {
        d.classList.add("fo-box"); d.classList.toggle("sel", m.key === sel); d.tabIndex = 0; d.setAttribute("role", "button"); d.draggable = m.parent != null;
        d.setAttribute("aria-label", m.role_title + ", " + m.model + ", " + TT.kids(members, i).length + " reports. Select to edit.");
        d.appendChild(el("b", null, m.role_title || "?"));
        var r = el("div", "fo-meta"), nk = TT.kids(members, i).length;
        r.appendChild(el("span", "t-chip m-" + m.model, m.model)); r.appendChild(el("span", "muted small", nk ? plural(nk, "report") : m.effort + " effort")); d.appendChild(r);
        var add = el("button", "fo-add", "+"); add.type = "button"; add.setAttribute("aria-label", "Add someone who reports to " + m.role_title);
        add.addEventListener("click", function (e) { e.stopPropagation(); addTo(m.key); }); d.appendChild(add);
        d.addEventListener("click", function () { selectKey(m.key); });
        d.addEventListener("keydown", function (e) { if ((e.key === "Enter" || e.key === " ") && e.target === d) { e.preventDefault(); selectKey(m.key); } });
        d.addEventListener("dragstart", function (e) { dragKey = m.key; e.dataTransfer.setData("text/plain", m.key); e.dataTransfer.effectAllowed = "move"; });
        d.addEventListener("dragend", function () { dragKey = null; $$(".fo-box.drop", cv).forEach(function (x) { x.classList.remove("drop"); }); });
        d.addEventListener("dragover", function (e) { if (dragKey && dragKey !== m.key) { e.preventDefault(); d.classList.add("drop"); } });
        d.addEventListener("dragleave", function () { d.classList.remove("drop"); });
        d.addEventListener("drop", function (e) {
          e.preventDefault(); d.classList.remove("drop"); var from = dragKey || e.dataTransfer.getData("text/plain"); dragKey = null;
          var fi = idx(from); if (fi < 0 || from === m.key) return;
          var r2 = TT.reparent(members, fi, idx(m.key)); if (!r2.ok) { toast(r2.why); return; }
          sel = from; setMembers(r2.members, true);
        });
      } });
      if (fitMode) { cv.scrollLeft = 0; cv.scrollTop = 0; }
      var sn = nodes[i0];
      if (sn) { var cr = cv.getBoundingClientRect(), nr = sn.getBoundingClientRect(); // bring the selected box into view inside the canvas only
        if (nr.left < cr.left + 8 || nr.right > cr.right - 8) cv.scrollLeft += (nr.left + nr.right) / 2 - (cr.left + cr.right) / 2;
        if (nr.top < cr.top + 8 || nr.bottom > cr.bottom - 24) cv.scrollTop += (nr.top + nr.bottom) / 2 - (cr.top + cr.bottom) / 2; }
      // the same tree as an outline: used on a phone, where a wide chart does not fit
      var ol = $("#orgoutline", f); ol.replaceChildren();
      TT.dfs(members).forEach(function (n) {
        var m = members[n.i], b = el("button", "fo-ol" + (m.key === sel ? " sel" : "")); b.type = "button"; b.setAttribute("role", "listitem"); b.style.marginLeft = (n.depth * 16) + "px";
        b.appendChild(el("b", null, m.role_title || "?")); b.appendChild(el("span", "t-chip m-" + m.model, m.model)); b.addEventListener("click", function () { selectKey(m.key); }); ol.appendChild(b);
      });
      drawPanel();
      var c = TT.counts(members);
      $("[data-fine-count]", f).textContent = plural(c.total, "agent") + " · " + c.fable + " Fable · " + c.opus + " Opus · " + c.sonnet + " Sonnet · " + c.haiku + " Haiku";
    }
    function addTo(k) {
      var p = idx(k), r = TT.addChild(members, p, { role_key: "engineer", role_title: "New agent", model: "sonnet" });
      if (!r.ok) { toast(r.why); return; }
      sel = r.members[r.index].key; setMembers(r.members, true);
      var t = $("#orgpanel input", f); if (t) { t.focus(); t.select(); }
    }
    function segment(host, vals, cur, onPick, label) {
      var s = el("div", "seg wide"); s.setAttribute("role", "group"); s.setAttribute("aria-label", label);
      vals.forEach(function (v) { var b = el("button", cur === v ? "on" : "", v.charAt(0).toUpperCase() + v.slice(1)); b.type = "button"; b.setAttribute("aria-pressed", cur === v ? "true" : "false"); b.addEventListener("click", function () { onPick(v); }); s.appendChild(b); });
      host.appendChild(s);
    }
    function drawPanel() {
      var p = $("#orgpanel", f), i = idx(sel); p.replaceChildren(); if (i < 0) return;
      var m = members[i], kids = TT.kids(members, i), boss = m.parent == null ? null : members[m.parent];
      p.appendChild(el("div", "eyebrow", "Selected")); p.appendChild(el("h4", null, m.role_title || "(no name)"));
      var lab = el("label", null, "Name"), inp = el("input"); inp.value = m.role_title; inp.maxLength = 40; inp.setAttribute("aria-label", "Name");
      inp.addEventListener("input", function () {
        var j = idx(sel); if (j < 0) return; members[j].role_title = inp.value; $("h4", p).textContent = inp.value || "(no name)";
        $$(".fo-box[data-key='" + sel + "'] b, .tt-node[data-key='" + sel + "'] b", f).forEach(function (b) { b.textContent = inp.value || "?"; });
        $$(".fo-ol.sel b", f).forEach(function (b) { b.textContent = inp.value || "?"; }); drawSimpleQuiet(); gate();
      });
      lab.appendChild(inp); p.appendChild(lab);
      var rl = el("label", null, "Reports to");
      if (m.parent == null) { rl.appendChild(el("span", "muted small", "Nobody on the team: the lead reports to you.")); }
      else {
        var rs = el("select"); rs.setAttribute("aria-label", "Reports to");
        TT.validParents(members, i).forEach(function (j) { var o = el("option", null, members[j].role_title || "(no name)"); o.value = members[j].key; if (j === m.parent) o.selected = true; rs.appendChild(o); });
        rs.addEventListener("change", function () { var r = TT.reparent(members, idx(sel), idx(rs.value)); if (!r.ok) { toast(r.why); drawPanel(); return; } setMembers(r.members, true); });
        rl.appendChild(rs);
      }
      p.appendChild(rl);
      var mw = el("div", "fld"); mw.appendChild(el("span", "lbl", "Model")); segment(mw, TT.MODELS, m.model, function (v) { members[idx(sel)].model = v; setMembers(members); }, "Model"); p.appendChild(mw);
      var ew = el("div", "fld"); ew.appendChild(el("span", "lbl", "Effort")); segment(ew, TT.EFFORTS, m.effort, function (v) { members[idx(sel)].effort = v; setMembers(members); }, "Effort"); p.appendChild(ew);
      var add = el("button", "fo-addbtn", "+ Add a report to " + (m.role_title || "this agent")); add.type = "button"; add.addEventListener("click", function () { addTo(sel); }); p.appendChild(add);
      p.appendChild(el("div", "grow"));
      if (boss) {
        var rm = el("button", "fo-rm", "Remove " + (m.role_title || "this agent") + (kids.length ? " (its " + plural(kids.length, "report") + " move up to " + (boss.role_title || "its manager") + ")" : "")); rm.type = "button";
        rm.addEventListener("click", function () { var r = TT.remove(members, idx(sel)); if (!r.ok) { toast(r.why); return; } sel = members[m.parent].key; setMembers(r.members, true); }); p.appendChild(rm);
      } else p.appendChild(el("p", "muted small", "The lead cannot be removed."));
    }
    function drawSimpleQuiet() { var c = TT.counts(members); $("[data-prev-title]", f).textContent = "Preview · " + plural(c.total, "agent"); }
    function initLevels() {
      $$("[data-seg]", f).forEach(function (s) { $$("button", s).forEach(function (b) { b.addEventListener("click", function () { if (!lv) return; var k = s.getAttribute("data-seg"); lv[k === "lead" ? "leadModel" : k + "Model"] = b.getAttribute("data-v"); applyLevels(); }); }); });
      $$("[data-step-of]", f).forEach(function (s) { $$("button", s).forEach(function (b) { b.addEventListener("click", function () { if (!lv) return; var k = s.getAttribute("data-step-of"); lv[k] = Math.max(0, lv[k] + Number(b.getAttribute("data-d"))); applyLevels(); }); }); });
      $$("[data-preset]", f).forEach(function (b) { b.addEventListener("click", function () { var v = b.getAttribute("data-preset").split(","); lv = Object.assign({}, lv || TT.LEVELS_DEFAULT, { managers: Number(v[0]), engineers: Number(v[1]) }); applyLevels(); }); });
      $$("[data-finetune]", f).forEach(function (b) { b.addEventListener("click", openFine); });
      $("[data-simple-back]", f).addEventListener("click", closeFine);
      $$("[data-zoom]", f).forEach(function (b) { b.addEventListener("click", function () {
        var z = b.getAttribute("data-zoom"); if (z === "fit") fitMode = true; else { fitMode = false; zoom = Math.max(0.25, Math.min(2, Math.round((zoom + (z === "in" ? 0.15 : -0.15)) * 100) / 100)); }
        drawFine(); }); });
      $("[data-reset-levels]", f).addEventListener("click", function () { lv = Object.assign({}, TT.LEVELS_DEFAULT); applyLevels(); });
      applyLevels();
    }
    // page 1 is enough to create a team: it says what the other pages hold, and they stay one press away
    var purpose = f.elements.purpose, job = f.elements.first_job, done = f.elements.first_done, words = Number($("#wiz-body", f).getAttribute("data-words")) || 3;
    function quick() {
      var c = TT.counts(members), h = $("input[name=host]:checked", f), a = $("input[name=pol_claude_account]:checked", f), perm = $("select[name=pol_permission]", f);
      var models = MODELS.filter(function (m) { return c[m]; }).map(function (m) { return c[m] + " " + m.charAt(0).toUpperCase() + m.slice(1); }).join(", ");
      $("[data-quick]", f).textContent = [plural(c.total, "agent") + " (" + models + ")", h ? h.getAttribute("data-name") : "", a ? a.getAttribute("data-name") : "", home.value || "a new folder in ~/dev", perm ? perm.options[perm.selectedIndex].textContent.replace(" (recommended)", "") : ""].filter(Boolean).join(" · ");
      $("[data-first-done]", f).hidden = !job.value.trim();
    }
    function problems() {
      var p = [];
      if (!slug.value || slug.value.length < 2) p.push("a name (2+ letters)");
      if (purpose.value.trim().split(/\s+/).filter(Boolean).length < words) p.push("what the team is for, in a few words");
      if (job.value.trim() && !done.value.trim()) p.push("when the first job is done");
      if (step >= 3 && !members.length) p.push("a lead"); if (members.some(function (m) { return !(m.role_title || "").trim(); })) p.push("a title for every role");
      return p;
    }
    function gate() { var p = problems(); need.textContent = p.length ? "Still needed: " + p.join(", ") : ""; var c = $("[data-create]", f); $("[data-next]", f).disabled = step === 1 ? slug.value.length < 2 : p.length > 0; c.disabled = p.length > 0 || c.hasAttribute("data-off"); if (step === 1) quick(); }
    function show(n) {
      step = Math.max(1, Math.min(5, n));
      $$("[data-pane]", f).forEach(function (s) { s.hidden = Number(s.getAttribute("data-pane")) !== step; });
      $$(".t-rail li", f).forEach(function (li) { var i = Number(li.getAttribute("data-step")); li.classList.toggle("on", i === step); li.classList.toggle("done", i < step); });
      $("[data-back]", f).hidden = step === 1; $("[data-next]", f).hidden = step === 5; $("[data-next]", f).textContent = step === 1 ? "Change details" : "Next"; $("[data-next]", f).classList.toggle("primary", step !== 1); $("[data-create]", f).hidden = step !== 1 && step !== 5;
      if (step === 5) review(); if (step === 3 && !fine) drawSimple(); gate();
    }
    function review() {
      var r = $("#review", f); r.replaceChildren(); var dl = el("dl");
      function row(k, v) { dl.appendChild(el("dt", null, k)); dl.appendChild(el("dd", null, v)); }
      row("Team", (name.value || slug.value) + " (" + slug.value + ")"); var place = $("input[name=host]:checked", f); row("Host", place ? place.getAttribute("data-name") : ""); var acc = $("input[name=pol_claude_account]:checked", f); if (acc) row("Claude account", acc.getAttribute("data-name")); row("Directory", home.value); row("For", purpose.value.trim()); if (job.value.trim()) row("First job", job.value.trim()); if (dirpick.value && dirpick.value.slice(-1) !== "/") row("Note", "This folder already has a project: the team setup adds a .agent-team folder and a marked section to its CLAUDE.md (your text is kept).");
      var c = TT.counts(members), tr = el("div", "t-tree"); dl.appendChild(el("dt", null, "Agents"));
      var dd = el("dd"); dd.appendChild(el("div", "muted small", plural(c.total, "agent") + " · " + c.fable + " Fable · " + c.opus + " Opus · " + c.sonnet + " Sonnet · " + c.haiku + " Haiku")); dd.appendChild(tr); dl.appendChild(dd);
      drawTree(tr, members, { size: { w: 104, h: 30, gx: 8, gy: 22 }, node: compactNode });
      row("Creates", members.length + " hub identities, charter files in " + home.value + "/.agent-team/, a team room, and a tmux session team-" + slug.value);
      r.appendChild(dl);
    }
    function serialize() {
      f.elements.members.value = JSON.stringify(TT.toApi(members));
      var pol = {}; $$("select[name^=pol_], input[name^=pol_]:checked", f).forEach(function (s) { pol[s.name.slice(4)] = s.value; }); f.elements.policies.value = JSON.stringify(pol);
    }
    $("[data-next]", f).addEventListener("click", function () { if (step === 1 && slug.value.length < 2) { gate(); return; } show(step + 1); });
    $("[data-back]", f).addEventListener("click", function () { show(step - 1); });
    initLevels();
    f.addEventListener("htmx:configRequest", function (e) { serialize(); if (e.detail.parameters) { e.detail.parameters.members = f.elements.members.value; e.detail.parameters.policies = f.elements.policies.value; } });  // htmx has already collected the form: put the built values into this request
    f.addEventListener("htmx:beforeRequest", function (e) { if (problems().length || !members.length) { e.preventDefault(); gate(); } });
    f.addEventListener("htmx:beforeSwap", function (e) {
      if (e.detail.xhr.status >= 400) { e.detail.shouldSwap = false; need.textContent = errText(e.detail.xhr.responseText); need.classList.add("err"); }
    });
    f.addEventListener("htmx:afterSwap", function (ev) { var pr = $("#prog"); if (pr) { $(".dr-foot", f).hidden = true; $(".t-rail", f).hidden = true; watchRun(pr); } });
    sync(); show(1);
  }
  function watchRun(pr) {
    var id = pr.getAttribute("data-run"), steps = $$(".t-steps li", pr), again = $("#prog-retry", pr);
    again.addEventListener("click", function () {   // the same as Retry on the team's page, which then shows the steps
      again.disabled = true; again.textContent = "Trying again…";
      post("/dashboard/agents/teams/" + encodeURIComponent(pr.getAttribute("data-team")) + "/start", {}).then(function (r) {
        return r.text().then(function (t) {
          var er = $("#prog-err"); er.hidden = false; again.disabled = false; again.textContent = "Retry";
          if (!r.ok) { er.textContent = errText(t) || "It could not be started again."; return; }
          er.textContent = "It is being started again: the team’s page shows how far it is."; er.classList.remove("err"); again.hidden = true; $("#prog-open").hidden = false;
        });
      });
    });
    var es = window.Live.stream("/dashboard/agents/teams/runs/" + encodeURIComponent(id) + "/stream", { run: function (e) {
      var run; try { run = JSON.parse(e.data); } catch (x) { return; } if (!run) { es.close(); return; }
      run.steps.forEach(function (s, i) { if (steps[i]) { steps[i].setAttribute("data-state", s.state); $("em", steps[i]).textContent = s.detail || ""; } });
      var failed = run.steps.find(function (s) { return s.state === "failed"; });
      if (failed) { es.close(); var er = $("#prog-err"); er.hidden = false; er.textContent = "Failed at: " + failed.step + (failed.detail ? " (" + failed.detail + ")" : ""); $("#prog-retry").hidden = false; }
      else if (run.i >= run.steps.length) { es.close(); $("#prog-open").hidden = false; refresh("#teams-region"); }
    } });
  }

  // TASK-211b: what is selected is always listed as chips that can be taken off, even when search or a closed branch hides its row.
  function picked(f) {
    var total = 0;
    $$("[data-assign].pk", f).forEach(function (fs) {
      var box = $(".pk-chips", fs), seen = {};
      var on = $$(".pk-node input:checked", fs).filter(function (i) { if (seen[i.value]) return false; seen[i.value] = true; return true; });   // an agent in two teams: once
      box.replaceChildren();
      on.forEach(function (i) {
        var name = i.closest(".pk-row").querySelector(".pk-name").textContent;
        var chip = el("button", "pk-chip", name + " \u00d7"); chip.type = "button"; chip.setAttribute("data-value", i.value); chip.setAttribute("aria-label", "Remove " + name);
        box.appendChild(chip);
      });
      $(".pk-count", fs).textContent = on.length ? on.length + " selected" : "";
      if (!fs.hidden) total = on.length;
    });
    return total;
  }

  // ---------------------------------------------------------------- the assignee picker (TASK-211): search, disclosure, arrows
  function initPicker(f) {
    function open(btn, yes) { btn.setAttribute("aria-expanded", yes ? "true" : "false"); var ul = btn.closest(".pk-node").querySelector(":scope > .pk-kids"); if (ul) ul.hidden = !yes; }
    function filter(fs, q) {
      var words = q.toLowerCase().split(/\s+/).filter(Boolean);
      function hit(text) { return words.every(function (w) { return text.indexOf(w) >= 0; }); }
      function walk(li, groupHit) {   // shown when it matches, or something under it does
        var self = !words.length || groupHit || hit(li.getAttribute("data-text") || ""), below = false;
        $$(":scope > .pk-kids > .pk-node", li).forEach(function (c) { below = walk(c, groupHit) || below; });
        li.hidden = !(self || below);
        var btn = li.querySelector(":scope > .pk-line > .pk-more");
        if (btn) { if (words.length && below) open(btn, true); else if (!words.length) open(btn, !!li.querySelector(".pk-kids input:checked")); }
        return self || below;
      }
      var any = false;
      $$(".pk-list > .pk-group, .pk-list > ul", fs).forEach(function (g) {
        var groupHit = words.length && hit(g.getAttribute("data-text") || ""), shown = false;
        $$(":scope > ul > .pk-node, :scope > .pk-node", g).forEach(function (li) { shown = walk(li, groupHit) || shown; });
        g.hidden = !shown; any = any || shown;
      });
      var none = $(".pk-none", fs); if (none) none.hidden = any || !words.length;
    }
    function visible(fs) { return $$(".pk-node input", fs).filter(function (i) { return !i.closest("[hidden]:not(fieldset)"); }); }
    $$("[data-assign].pk", f).forEach(function (fs) {
      var q = $("[data-pk-search]", fs);
      q.addEventListener("input", function () { filter(fs, q.value); });
      fs.addEventListener("click", function (e) {
        var b = e.target.closest(".pk-more"); if (b) open(b, b.getAttribute("aria-expanded") !== "true");
        var chip = e.target.closest(".pk-chip"); if (!chip) return;
        $$(".pk-node input:checked", fs).forEach(function (i) { if (i.value === chip.getAttribute("data-value")) i.checked = false; });
        f.dispatchEvent(new Event("change", { bubbles: true }));
        var next = $(".pk-chip", fs); (next || q).focus();
      });
      fs.addEventListener("keydown", function (e) {
        var rows = visible(fs), at = rows.indexOf(e.target);
        if (e.target === q) {
          if (e.key === "Enter") { e.preventDefault(); if (rows.length === 1) rows[0].click(); }   // never submits the form by accident
          else if (e.key === "ArrowDown" && rows.length) { e.preventDefault(); rows[0].focus(); }
          return;
        }
        if (at < 0) return;
        var node = e.target.closest(".pk-node"), btn = node.querySelector(":scope > .pk-line > .pk-more");
        if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); var next = at + (e.key === "ArrowDown" ? 1 : -1); if (next < 0) q.focus(); else if (rows[next]) rows[next].focus(); }
        else if (e.key === "ArrowRight" && btn) { e.preventDefault(); open(btn, true); }
        else if (e.key === "ArrowLeft") {
          e.preventDefault();
          if (btn && btn.getAttribute("aria-expanded") === "true") open(btn, false);
          else { var up = node.parentNode.closest(".pk-node"); if (up) up.querySelector(":scope > .pk-line input").focus(); }
        }
        else if (e.key === "Enter") { e.preventDefault(); e.target.click(); }
      });
    });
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
      var n = picked(f);
      need.textContent = (miss.length ? "Still needed: " + miss.join(", ") : "Ready to create") + (n ? " \u00b7 " + n + " selected" : ""); btn.disabled = miss.length > 0;
    }
    initPicker(f);
    f.addEventListener("input", check); f.addEventListener("change", function (e) { if (e.target.name === "scope") { $$("[data-assign] input", f).forEach(function (i) { i.checked = false; }); } check(); });
    var drop = $("[data-drop]", f);
    if (drop) {
      var pick = el("input"); pick.type = "file"; pick.multiple = true; pick.hidden = true; drop.appendChild(pick);
      // F6: each file is uploaded at once; its id travels with the form, which claims it when the directive is created
      function names(files) {
        Array.prototype.forEach.call(files, function (file) {
          var row = drop.parentNode.insertBefore(el("div", "muted small", file.name + " \u2026"), drop.nextSibling), data = new FormData();
          data.append("file", file);
          fetch("/dashboard/work/directive-files", { method: "POST", credentials: "same-origin", headers: { "HX-Request": "true" }, body: data })
            .then(function (r) { return r.text().then(function (h) { return [r.ok, h]; }); }).then(function (x) {
              if (!x[0]) { row.textContent = file.name + ": " + errText(x[1]); return; }
              var id = el("input"); id.type = "hidden"; id.name = "file_ids"; id.value = JSON.parse(x[1]).id; row.textContent = file.name + " \u2713"; row.appendChild(id);
            }).catch(function () { row.textContent = file.name + ": upload failed"; });
        });
      }
      drop.addEventListener("click", function () { pick.click(); }); pick.addEventListener("change", function () { names(pick.files); pick.value = ""; });
      drop.addEventListener("dragover", function (e) { e.preventDefault(); drop.classList.add("over"); }); drop.addEventListener("dragleave", function () { drop.classList.remove("over"); });
      drop.addEventListener("drop", function (e) { e.preventDefault(); drop.classList.remove("over"); names(e.dataTransfer.files); });
    }
    f.addEventListener("htmx:beforeRequest", function () {  // optimistic: show the row at once, roll it back if the hub refuses
      err.hidden = true; var rows = $("#drows"); if (rows) { var ph = el("div", "t-card drow pending", f.elements.title.value + " (creating…)"); ph.id = "opt-row"; rows.insertBefore(ph, rows.firstChild); }
    });
    f.addEventListener("htmx:beforeSwap", function (e) {
      e.detail.shouldSwap = false; var xhr = e.detail.xhr, opt = $("#opt-row");
      if (xhr.status >= 400) { if (opt) opt.remove(); err.hidden = false; err.textContent = errText(xhr.responseText); return; }
      closeDrawer(); toast("Project created"); refresh("#drows,#health,#tdirs,#stats");
    });
    check();
  }

  // ---------------------------------------------------------------- Team pipeline: drag, keyboard, optimistic moves with rollback
  var STAGES = ["backlog", "in_progress", "blocked", "review", "complete"];
  var LABEL = { backlog: "Backlog", in_progress: "In progress", blocked: "Blocked", review: "Review", complete: "Complete" };
  // the team page's board and the Work page's pipeline (WORK-PROJECTS): the same cards, keys and rules
  var CARD = ".tcard, .lcard[data-moves]", COL = ".t-board .col, .t-lboard .col";
  var board = function () { return $(".t-board, .t-lboard"); };
  var cardOf = function (id) { return $('.tcard[data-task="' + CSS.escape(id) + '"], .lcard[data-moves][data-task="' + CSS.escape(id) + '"]'); };
  function counts() { $$(".t-board .col").forEach(function (c) { $(".n", c).textContent = $$(".tcard", c).length; var none = $(".none", c), has = $$(".tcard", c).length; if (none) none.hidden = has > 0; }); }
  function moveCard(card, stage, extra) {
    var tid = card.getAttribute("data-tid") || (board() || {}).getAttribute("data-team") || (($("[data-team]") || {}).getAttribute && $("[data-team]").getAttribute("data-team"));
    var from = card.getAttribute("data-stage"), fromBox = card.parentNode, next = card.nextSibling;
    var dest = $('.col[data-stage="' + stage + '"] .cards', board()); if (!dest) return;
    dest.appendChild(card); card.setAttribute("data-stage", stage); card.classList.add("pending"); counts();   // optimistic
    var fields = Object.assign({ stage: stage }, extra || {});
    post("/dashboard/work/teams/" + encodeURIComponent(tid) + "/tasks/" + encodeURIComponent(card.getAttribute("data-task")) + "/move", fields)
      .then(function (r) { return r.text().then(function (t) { return [r.ok, t]; }); })
      .then(function (x) {
        card.classList.remove("pending");
        if (!x[0]) { rollback(x[1]); return; }
        refresh("#pipeline,#stats,#tdirs,#team-needs,#loose,#drows,#health");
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
    if (e.target && (e.target.id === "pipeline" || e.target.id === "loose") && lastMoved && Date.now() - lastMovedAt < 4000) { var c = cardOf(lastMoved); if (c) c.focus(); }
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
    var named = function (s) { var c = $('.t-lboard .col[data-stage="' + s + '"]'); return c ? c.getAttribute("aria-label") : LABEL[s]; };  // Work says Open and Done
    if (allowed.indexOf(stage) < 0) { toast("A task in " + named(card.getAttribute("data-stage")) + " cannot move to " + named(stage) + "."); return; }
    if (stage === "blocked") askBlock(card); else moveCard(card, stage);
  }
  doc.addEventListener("dragstart", function (e) { var c = e.target.closest ? e.target.closest(CARD) : null; if (!c) return; c.classList.add("dragging"); e.dataTransfer.setData("text/plain", c.getAttribute("data-task")); e.dataTransfer.effectAllowed = "move"; });
  doc.addEventListener("dragend", function (e) { var c = e.target.closest ? e.target.closest(CARD) : null; if (c) c.classList.remove("dragging"); $$(".col.over").forEach(function (x) { x.classList.remove("over"); }); });
  doc.addEventListener("dragover", function (e) { var col = e.target.closest ? e.target.closest(COL) : null; if (col) { e.preventDefault(); $$(".col.over").forEach(function (x) { if (x !== col) x.classList.remove("over"); }); col.classList.add("over"); } });
  doc.addEventListener("drop", function (e) {
    var col = e.target.closest ? e.target.closest(COL) : null; if (!col) return; e.preventDefault(); col.classList.remove("over");
    var id = e.dataTransfer.getData("text/plain"), card = cardOf(id); if (card && card.getAttribute("data-stage") !== col.getAttribute("data-stage")) requestMove(card, col.getAttribute("data-stage"));
  });
  doc.addEventListener("keydown", function (e) {
    var c = e.target.closest ? e.target.closest(CARD) : null; if (!c || (e.key !== "ArrowLeft" && e.key !== "ArrowRight")) return;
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
  doc.body.addEventListener("htmx:beforeSwap", function (e) { var t = e.target; if (t && t.id === "msgs" && e.detail.xhr.status >= 400) { e.detail.shouldSwap = false; toast(errText(e.detail.xhr.responseText)); } });
  if (location.hash.indexOf("#task-") === 0) { doc.body.addEventListener("htmx:afterSwap", function once(e) { if (e.target.id !== "pipeline") return; var c = $('.tcard[data-task="' + CSS.escape(location.hash.slice(6)) + '"]'); if (c) { c.focus(); c.scrollIntoView({ block: "center" }); } doc.body.removeEventListener("htmx:afterSwap", once); }); }
})();

/* PIPELINE-TRUTH: a fold marked data-remember stays as the owner left it (toggle does not bubble: capture). */
(function () {
  "use strict";
  function key(d) { return d && d.getAttribute && d.getAttribute("data-remember"); }
  document.addEventListener("toggle", function (e) {
    var k = key(e.target);
    if (k) { try { localStorage.setItem("fold." + k, e.target.open ? "1" : ""); } catch (x) { /* not remembered */ } }
  }, true);
  document.addEventListener("htmx:afterSwap", function () {
    document.querySelectorAll("details[data-remember]").forEach(function (d) {
      try { if (localStorage.getItem("fold." + key(d)) === "1") d.open = true; } catch (x) { /* stays folded */ }
    });
  });
})();
