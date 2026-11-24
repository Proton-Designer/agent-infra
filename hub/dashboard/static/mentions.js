/* @mention parsing for the composer (TASK-170): pure functions, no DOM, no network. A candidate is {id, names: [id, alias...]}.
   A mention is an @name at the start of the text or after whitespace / opening punctuation (never inside an email or a word),
   made of [A-Za-z0-9_.-] and ending in a letter, digit or underscore (so "@duet." and "@duet," mention duet). Names that match
   no candidate stay plain text. The result is the real agent ids (an alias is resolved to the agent it names). */
(function (root) {
  "use strict";
  var M = {};
  var TOKEN = /(^|[^A-Za-z0-9_.@\/\\])@([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?)/g;

  function table(cands) {
    var t = {};
    (cands || []).forEach(function (c) { (c.names || [c.id]).concat([c.id]).forEach(function (n) { t[String(n).toLowerCase()] = c.id; }); });
    return t;
  }
  // every mention token in the text that names a candidate: [{start, end, name, id}] (start is the index of the @)
  M.tokens = function (text, cands) {
    var t = table(cands), out = [], m;
    TOKEN.lastIndex = 0;
    while ((m = TOKEN.exec(text || ""))) {
      var id = t[m[2].toLowerCase()];
      if (id) out.push({ start: m.index + m[1].length, end: m.index + m[1].length + 1 + m[2].length, name: m[2], id: id });
    }
    return out;
  };
  // the distinct agent ids to put in the message's `mentions`, in order of first appearance
  M.parse = function (text, cands) {
    var seen = {}, out = [];
    M.tokens(text, cands).forEach(function (k) { if (!seen[k.id]) { seen[k.id] = 1; out.push(k.id); } });
    return out;
  };
  // is the caret inside an @query? -> {start, query} (start = index of the @) or null
  M.active = function (text, caret) {
    var before = String(text || "").slice(0, caret), m = /(^|[^A-Za-z0-9_.@\/\\])@([A-Za-z0-9_.-]*)$/.exec(before);
    return m ? { start: before.length - m[2].length - 1, query: m[2] } : null;
  };
  // candidates whose name starts with (then contains) the query, best first; one row per name, at most `max`
  M.filter = function (cands, query, max) {
    var q = String(query || "").toLowerCase(), pre = [], sub = [];
    (cands || []).forEach(function (c) {
      (c.names || [c.id]).forEach(function (n) {
        var l = String(n).toLowerCase(), row = { id: c.id, name: n, alias: n !== c.id };
        if (!q || l.indexOf(q) === 0) pre.push(row); else if (l.indexOf(q) > 0) sub.push(row);
      });
    });
    return pre.concat(sub).slice(0, max || 6);
  };
  // replace the active @query with `@name ` -> {text, caret}
  M.insert = function (text, act, caret, name) {
    var ins = "@" + name + " ";
    return { text: text.slice(0, act.start) + ins + text.slice(caret), caret: act.start + ins.length };
  };

  root.Mentions = M;
  if (typeof module !== "undefined" && module.exports) module.exports = M;
})(typeof window !== "undefined" ? window : this);
