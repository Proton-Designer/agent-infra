// NIGHT-1 item 25: the one search of the console (top bar, Ctrl/Cmd-K). Pages and actions are known here and answer at once; teams,
// agents, projects, tasks, chats and messages come from the hub, Brain notes after them. Empty box: what was opened lately, then what
// can be done. Keyboard first: arrows, Enter, Esc. Every label is written as text, never as markup.
(function () {
  "use strict";
  var doc = document, box = null, shown = [], hits = [], notes = [], sel = 0, asked = 0, wait = 0;
  var RECENT = "os-recent", OPEN = "os-open";
  function $(s, el) { return (el || doc).querySelector(s); }
  function act(label, page, drawer, also) { return { kind: "Actions", label: label, page: page, drawer: drawer, also: also || "" }; }
  function go(label, href, also) { return { kind: "Pages", label: label, href: href, also: also || "" }; }
  var KNOWN = [
    act("New task", "/dashboard/work", "/dashboard/work/tasks/new?more=1", "add create"),
    act("New project", "/dashboard/work", "/dashboard/work/directives/new", "add create directive"),
    act("New team", "/dashboard/agents", "/dashboard/agents/teams/new", "add create agents"),
    { kind: "Actions", label: "Theme: Light", theme: "light", also: "appearance" },
    { kind: "Actions", label: "Theme: Dark", theme: "dark", also: "appearance" },
    { kind: "Actions", label: "Theme: System", theme: "system", also: "appearance" },
    go("Home", "/dashboard", "needs you overview"), go("Work", "/dashboard/work", "projects tasks pipeline"), go("Chat", "/dashboard/channels", "rooms messages"),
    go("Agents", "/dashboard/agents", "teams"), go("Brain", "/dashboard/brain", "notes graph"), go("Activity", "/dashboard/activity", "log"),
    go("Settings: Source Ingestion", "/dashboard/board/settings", "sources sorting mail calendar drive messages"),
    go("Settings: Agent rules", "/dashboard/rules", "presets"), go("Settings: Security", "/dashboard/security", "pause tokens"),
    go("Settings: System", "/dashboard/setup", "setup connect events"), go("Settings: About you", "/dashboard/board/about", "facts memory"),
    go("Who owns what", "/dashboard/board/owners", "owners domains"),
    go("Settings: Trial", "/dashboard/board/trial", "sorter what it would do")
  ];
  // each section and switch inside Settings, by its words: found by asking, not listed in the empty box
  function part(label, href, also) { return { kind: "Inside Settings and Agents", label: label, href: href, also: also || "" }; }
  var PARTS = [
    part("Source Ingestion: Sources", "/dashboard/board/settings#s-sources", "connect mail calendar drive messages accounts"),
    part("Source Ingestion: Sorting", "/dashboard/board/settings#s-sorting", "sorter haiku trial"),
    part("Source Ingestion: Features", "/dashboard/board/settings#s-parts", "parts switches on off trial"),
    part("Source Ingestion: Privacy, delete after", "/dashboard/board/settings#s-privacy", "retention keep days remove"),
    part("System: Claude accounts", "/dashboard/setup#claude-accounts", "sign in login plan"),
    part("System: Cloud sessions", "/dashboard/setup#cloud", "remote machine cost"),
    part("System: Waits on you", "/dashboard/setup#blocker-pass", "blocker pass stuck"),
    part("System: Alerts", "/dashboard/setup#alerts", "ring quiet levels phone notification sound"),
    part("System: Test and system events", "/dashboard/setup#kept-h", "kept hidden notices"),
    part("Security: Connections", "/dashboard/security#connections", "oauth approve deny cloud agents"),
    part("Security: Safety tests", "/dashboard/security#health", "drills self-test attack"),
    part("Security: Speed and size", "/dashboard/security#speed", "slow memory database"),
    part("Security: Access", "/dashboard/security#access", "tokens renew revoke who can reach"),
    part("Security: Switches", "/dashboard/security#switches", "pause stop public exposure bridge ring"),
    part("Security: Audit log", "/dashboard/security#audit-section", "history who did what"),
    part("About you: What agents know about you", "/dashboard/board/about#b-facts", "facts memory"),
    part("Who owns what: Who may speak for you", "/dashboard/board/owners#h-speak", "speakers agents"),
    part("Who owns what: What counts as important", "/dashboard/board/owners#h-cats", "urgent categories"),
    part("Who owns what: When two agents find the same thing", "/dashboard/board/owners", "duplicate"),
    part("Agent rules: Gates", "/dashboard/rules#gates", "claims checks evidence"),
    part("System: Connect your apps", "/dashboard/setup", "add app connector"),
    part("System: Home", "/dashboard/setup", "home page style"),
    part("Trial: How often it was right", "/dashboard/board/trial", "sorter accuracy"),
    part("Trial: What it learned from you", "/dashboard/board/trial", "sorter examples"),
    part("Trial: What it sorted", "/dashboard/board/trial", "sorter results"),
    part("Trial: What it cost", "/dashboard/board/trial", "sorter usage"),
    part("Trial: Who Haiku chooses from", "/dashboard/board/trial#h-who", "sorter router notes"),
    part("Agents: Machines", "/dashboard/agents#resources", "computers mini laptop memory cpu"),
    part("Agents: Sleep when idle", "/dashboard/agents", "sleep always on idle wake")
  ];

  function recent() { try { var v = JSON.parse(localStorage.getItem(RECENT) || "[]"); return Array.isArray(v) ? v.filter(safe).slice(0, 6) : []; } catch (e) { return []; } }
  function local(u) { return typeof u === "string" && u.indexOf("/dashboard") === 0; }
  function safe(it) { return it && typeof it.label === "string" && (it.theme || (it.drawer ? local(it.drawer) && local(it.page) : it.href ? local(it.href) : /^https:\/\//.test(it.out || ""))); }
  function keep(it) {
    if (it.theme) return;
    var copy = { kind: it.kind, label: it.label, hint: it.hint, href: it.href, page: it.page, drawer: it.drawer, out: it.out };
    var rest = recent().filter(function (r) { return r.label !== it.label || r.kind !== it.kind; });
    try { localStorage.setItem(RECENT, JSON.stringify([copy].concat(rest).slice(0, 6))); } catch (e) {}
  }

  // a drawer lives on its own page: go there first, then open it
  function drawer(url) { var b = doc.createElement("button"); b.type = "button"; b.hidden = true; b.setAttribute("data-drawer", url); doc.body.appendChild(b); b.click(); b.remove(); }
  function open(it) {
    keep(it);
    if (box && box.open) box.close();
    if (it.theme) { window.HubTheme.set(it.theme); return; }
    if (it.out) { window.open(it.out, "_blank", "noopener"); return; }
    if (it.drawer) {
      if (location.pathname === it.page) {  // the address changes before a swapped-in screen listens: a press made now would be lost
        var nav = window.HubNav;
        (nav && nav.ready ? nav.ready() : Promise.resolve()).then(function () { if (location.pathname === it.page) drawer(it.drawer); });
        return;
      }
      try { sessionStorage.setItem(OPEN, JSON.stringify({ page: it.page, drawer: it.drawer })); } catch (e) {}
      location.assign(it.page); return;
    }
    location.assign(it.href);
  }
  window.addEventListener("load", function () {
    var w = null;
    try { w = JSON.parse(sessionStorage.getItem(OPEN) || "null"); sessionStorage.removeItem(OPEN); } catch (e) {}
    if (w && location.pathname === w.page && local(w.drawer)) drawer(w.drawer);
  });

  function matches(q) {
    var words = q.toLowerCase().split(/\s+/), all = KNOWN.concat(PARTS);
    function hay(it) { return (it.label + " " + it.also).toLowerCase(); }
    var exact = all.filter(function (it) { var h = hay(it); return words.every(function (w) { return h.indexOf(w) >= 0; }); });
    if (exact.length) return exact;
    // one wrong, missing or extra letter is forgiven in a word of four letters or more
    return all.filter(function (it) {
      var h = hay(it), parts = h.split(/[^a-z0-9]+/);
      return words.every(function (w) { return h.indexOf(w) >= 0 || (w.length >= 4 && parts.some(function (p) { return near(w, p); })); });
    });
  }
  function near(a, b) {
    if (Math.abs(a.length - b.length) > 1) return false;
    var i = 0;
    while (i < a.length && a[i] === b[i]) i++;
    return a.slice(i + 1) === b.slice(i + 1) || a.slice(i) === b.slice(i + 1) || a.slice(i + 1) === b.slice(i);
  }
  function groups(q) {
    if (!q) {
      var r = recent().map(function (it) { var c = Object.assign({}, it); c.group = "Recent"; return c; });
      var had = r.map(function (it) { return it.label; });  // an action opened lately stands once, under Recent
      return r.concat(KNOWN.filter(function (it) { return !it.theme && had.indexOf(it.label) < 0; }));
    }
    return matches(q).concat(hits, notes);
  }
  function render() {
    var q = $("input", box).value.trim(), ul = $("ul", box), last = "";
    shown = groups(q); sel = Math.max(0, Math.min(sel, shown.length - 1)); ul.replaceChildren();
    if (!shown.length) { var e = doc.createElement("li"); e.className = "empty"; e.textContent = "Nothing matches."; ul.appendChild(e); return; }
    shown.forEach(function (it, i) {
      var g = it.group || it.kind;
      if (g !== last) { var h = doc.createElement("li"); h.className = "grp"; h.setAttribute("role", "presentation"); h.textContent = g; ul.appendChild(h); last = g; }
      var li = doc.createElement("li"), el = doc.createElement("button");
      li.setAttribute("role", "presentation"); el.type = "button"; el.id = "os-hit-" + i; el.setAttribute("role", "option"); el.setAttribute("aria-selected", i === sel ? "true" : "false");
      if (i === sel) li.className = "sel";
      var name = doc.createElement("span"); name.textContent = it.label; el.appendChild(name);
      var hint = doc.createElement("span"); hint.className = "hint"; hint.textContent = it.hint || (it.group ? it.kind : ""); el.appendChild(hint);
      el.addEventListener("click", function () { open(it); });
      li.appendChild(el); ul.appendChild(li);
    });
    $("input", box).setAttribute("aria-activedescendant", "os-hit-" + sel);
    var at = $("li.sel", ul); if (at) at.scrollIntoView({ block: "nearest" });
  }
  function get(url) { return fetch(url, { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : { hits: [] }; }).catch(function () { return { hits: [] }; }); }
  function ask() {
    var q = $("input", box).value.trim(), mine = ++asked;
    clearTimeout(wait);
    if (!q) { hits = []; notes = []; return; }
    wait = setTimeout(function () {
      var words = "?q=" + encodeURIComponent(q);
      get("/dashboard/search.json" + words).then(function (d) { if (mine === asked) { hits = d.hits.filter(safe); render(); } });
      get("/dashboard/search/notes.json" + words).then(function (d) { if (mine === asked) { notes = d.hits.filter(safe); render(); } });
    }, 120);
  }

  // NIGHT-1 item 37: a button whose form lives on another page (New project on Home opens on Work)
  doc.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-go-drawer]");
    if (b) open({ theme: "", page: b.getAttribute("data-go-page"), drawer: b.getAttribute("data-go-drawer"), label: b.textContent.trim(), kind: "Actions" });
  });
  window.HubSearch = {
    open: function () {
      box = box || $("#palette"); if (!box || !box.showModal) return;
      var input = $("input", box); input.value = ""; sel = 0; hits = []; notes = []; asked++; render();
      if (!box.open) box.showModal();
      input.focus();
    }
  };
  doc.addEventListener("keydown", function (e) {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); window.HubSearch.open(); return; }
    if (!box || !box.open) return;
    if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, shown.length - 1); render(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); render(); }
    else if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); if (shown[sel]) open(shown[sel]); }
  });
  doc.addEventListener("input", function (e) {
    if (!box || !box.open || !e.target.closest(".palette")) return;
    sel = 0; hits = []; notes = []; ask(); render();
  });
  doc.addEventListener("click", function (e) { if (box && box.open && e.target === box) box.close(); });
})();
