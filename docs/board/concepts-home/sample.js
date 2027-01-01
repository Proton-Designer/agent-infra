/* Made-up data, the same for the three concepts; ?n=1, 7 or 40 sets how much of it. Nothing in it is real. Times are minutes from now: below 0 is over. */
window.SAMPLE = {
  hello: "Good morning", date: "Friday, January 1", away: "since 11 PM",
  domains: [{ id: "shop", name: "Shop" }, { id: "school", name: "School" }, { id: "home", name: "Home" }, { id: "tools", name: "Tools" }],
  projects: [
    { id: "site", name: "New shop website", domain: "shop", owner: "Web team", done: 7, total: 11, working: 3, due: "Jan 9" },
    { id: "labels", name: "Coffee bag labels", domain: "shop", owner: "Dot", done: 2, total: 4, working: 0, due: "Jan 5" },
    { id: "stock", name: "Stock count", domain: "shop", owner: "Boro", done: 5, total: 5, working: 0 },
    { id: "essay", name: "History essay", domain: "school", owner: "Ada", done: 3, total: 6, working: 1, due: "Jan 7" },
    { id: "study", name: "Study plan for spring", domain: "school", owner: "Ada", done: 1, total: 3, working: 1 },
    { id: "trip", name: "Weekend trip", domain: "home", owner: "Cleo", done: 4, total: 6, working: 0, due: "Jan 15" },
    { id: "bills", name: "Subscriptions", domain: "home", owner: "Cleo", done: 8, total: 9, working: 1 },
    { id: "backup", name: "Backups every night", domain: "tools", owner: "Boro", done: 3, total: 8, working: 2 },
    { id: "speed", name: "Faster test runs", domain: "tools", owner: "Build team", done: 6, total: 9, working: 2 }
  ],
  needs: [
    { id: "n1", project: "labels", kind: "Decide", who: "Dot", min: 2, due: "today", title: "Which label goes to the printer?",
      points: ["Both fit the 250 g bag and both are ready to print.", "The printer needs the file by 4 PM for delivery on Tuesday."],
      options: [{ name: "The green one", why: "Costs the same. Easier to read from a distance." }, { name: "The plain one", why: "Matches the bags you have left." }],
      otherwise: "The labels arrive a week later." },
    { id: "n2", project: "trip", kind: "Decide", who: "Cleo", min: 3, due: "tomorrow", title: "Book the cabin by the lake?",
      points: ["It sleeps six and can be canceled until Jan 10.", "The other cabin costs less but is an hour farther."],
      options: [{ name: "Book it", why: "Held in your name until you pay." }, { name: "Take the other one", why: "Saves 60 dollars, one hour more each way." }],
      otherwise: "The hold on the cabin ends tomorrow at noon." },
    { id: "n3", project: "site", kind: "Review", who: "Web team", min: 8, title: "Is the front page right?",
      points: ["Text and pictures are final, the shop itself is next.", "Three people tried it on a phone without help."],
      options: [{ name: "Yes, go on", why: "The team starts on the shop pages." }, { name: "Change something", why: "You write what, they come back today." }],
      otherwise: "The team works on smaller things meanwhile." }
  ],
  events: [
    { t: -600, project: "backup", by: "Boro", text: "The first full copy ran and was restored as a test." },
    { t: -540, project: "site", by: "Web team", text: "The menu works on small phones." },
    { t: -470, project: "speed", by: "Build team", text: "Slow tests now run side by side: 8 minutes became 3." },
    { t: -410, project: "essay", by: "Ada", text: "Found four sources that fit your question." },
    { t: -330, project: "bills", by: "Cleo", text: "Canceled two subscriptions nobody used." },
    { t: -290, project: "site", by: "Web team", text: "Pictures load in under a second." },
    { t: -240, project: "labels", by: "Dot", text: "Drew two labels that fit the small bag." },
    { t: -180, project: "stock", by: "Boro", text: "Counted everything. The list is complete." },
    { t: -120, project: "trip", by: "Cleo", text: "Compared five cabins and kept two." },
    { t: -75, project: "study", by: "Ada", text: "Put all exam dates into one plan." },
    { t: -40, project: "essay", by: "Ada", text: "Wrote the outline." },
    { t: -15, project: "speed", by: "Build team", text: "Started on the last three slow tests." }
  ],
  coming: [
    { t: 90, project: "study", text: "Study group, 10:30 AM" }, { t: 200, project: "bills", text: "One subscription renews at noon" },
    { t: 330, project: "labels", text: "The printer closes, 4 PM" }, { t: 420, project: "backup", text: "Tonight's copy starts, 6 PM" }
  ]
};
(function () {
  "use strict";
  var S = window.SAMPLE, q = Number(new URLSearchParams(location.search).get("n")) || 7, N = [1, 7, 40].indexOf(q) < 0 ? 7 : q, i;
  S.n = N;
  function more(pid, kind, who, min, title, a, b, otherwise, due) { S.needs.push({ id: "n" + (S.needs.length + 1), project: pid, kind: kind, who: who, min: min, due: due, title: title, points: ["Everything else for this is ready.", "You can change it later."], options: [{ name: a, why: "The work goes on at once." }, { name: b, why: "They come back with something else." }], otherwise: otherwise }); }
  more("essay", "Answer", "Ada", 2, "Which of the four sources may be quoted?", "All four", "Only the books", "Ada writes the parts without quotes.");
  more("backup", "Allow", "Boro", 1, "Delete copies older than a year?", "Delete them", "Keep everything", "The disk is full in about three weeks.", "Jan 20");
  more("bills", "Decide", "Cleo", 2, "Keep the music subscription?", "Keep it", "Cancel it", "It renews at noon.", "today");
  more("speed", "Review", "Build team", 5, "Are three minutes fast enough?", "Yes, stop here", "Keep going", "The team goes on with the last three tests.");
  var things = ["reading list", "garden plan", "photo archive", "price table", "newsletter", "recipe book", "bike repair", "piano practice", "map of the cellar", "gift list", "sign for the door", "summer course", "tax folder", "old laptop", "window seat", "tea selection", "delivery route", "class notes", "workshop", "calendar cleanup", "spare keys", "phone contract", "book shelf", "survey", "winter tires", "language course", "opening hours", "drawer labels", "slide deck", "choir weekend", "plant watering"];
  var starts = ["New ", "Better ", "Shorter ", "First "], asks = ["Is the {} right?", "Who should do the {}?", "Start the {} this week?", "Spend 20 dollars on the {}?"], people = ["Web team", "Ada", "Cleo", "Boro", "Dot", "Build team"];
  if (N === 40) {
    for (i = 0; S.projects.length < 40; i++) S.projects.push({ id: "p" + i, name: starts[i % 4] + things[i], domain: S.domains[(i * 3 + 1) % 4].id, owner: people[i % 6], done: i % 5 === 4 ? 2 + i % 7 : 1 + i * 2 % 5, total: i % 5 === 4 ? 2 + i % 7 : 4 + i * 3 % 7, working: i % 5 === 4 ? 0 : i % 3 });
    for (i = 0; S.needs.length < 40; i++) { var p = S.projects[9 + i * 2 % 24]; if (p.done === p.total) p = S.projects[9 + (i * 2 + 1) % 24]; if (p.done === p.total) p = S.projects[9]; more(p.id, ["Review", "Decide", "Decide", "Allow"][i % 4], p.owner, 1 + i % 6, asks[i % 4].replace("{}", p.name.replace(/^\w+ /, "")), "Yes", "No, something else", "It waits, other work goes on."); }
    for (i = 0; i < 31; i++) S.events.push({ t: -600 + i * 19, project: "p" + i, by: S.projects[9 + i].owner, text: "Finished the first part of the " + things[i] + "." });
    S.events.sort(function (a, b) { return a.t - b.t; });
  }
  /* an agent handed something from one project to another */
  S.links = [{ t: -290, from: "site", to: "speed" }, { t: -240, from: "stock", to: "labels" }, { t: -75, from: "essay", to: "study" }];
  S.teams = [["Web team", "New shop website", "w w w i"], ["Build team", "Faster test runs", "w w i"], ["Boro and helpers", "Backups every night", "w w"], ["Ada", "History essay", "w"], ["Cleo", "Weekend trip", "i"], ["Dot", "Coffee bag labels", "q"], ["Night watch", "Looks after the hub", "w i"]].map(function (t) { return { name: t[0], about: t[1], agents: t[2].split(" ") }; });
  S.notes = [["Ask if the labels could be round", "Dot", "sent"], ["Something warm to wear for the cabin", "Cleo", "sent"], ["Find out why the scale shows 3 grams too much", "", "ask"], ["Old photos to the new disk", "Boro", "sent"], ["Short text about the coffee from Peru", "Web team", "sent"], ["Practice questions for the history exam", "Ada", "wait"], ["A bell sound when the night copy fails", "Boro", "sent"]].map(function (t) { return { text: t[0], to: t[1], state: t[2] }; });
  S.news = [["A small model that runs on a phone reads handwriting", "Example Weekly"], ["Open tool checks web pages for people who cannot see", "Sample Journal"], ["Study: short tasks help agents finish more", "Example Papers"], ["New version of a popular graphics library", "Sample Releases"], ["Speech to text now works without a network", "Example Weekly"], ["How three schools use tutors that ask questions", "Sample Journal"], ["Cheaper computer time at night, a comparison", "Example Papers"]].map(function (t) { return { line: t[0], source: t[1] }; });
  for (i = 0; N === 40 && i < 33; i++) { S.teams.push({ name: "Team " + (i + 8), about: S.projects[i % 31 + 9].name, agents: "wwiqw".slice(0, 1 + i % 5).split("") }); S.notes.push({ text: "Look into the " + things[i % 31], to: people[i % 6], state: "sent" }); S.news.push({ line: "Example headline number " + (i + 8) + " about the " + things[i % 31], source: "Sample Journal" }); }
  S.plan = { day: 62, reset: "6 PM", week: 41, word: "Enough for today" };
  if (N === 1) { ["needs", "teams", "notes", "news", "coming"].forEach(function (k) { S[k].length = 1; }); S.projects = S.projects.filter(function (p) { return p.id === "labels"; }); S.events = S.events.filter(function (e) { return e.project === "labels"; }); S.links = []; S.coming = [{ t: 330, project: "labels", text: "The printer closes, 4 PM" }]; S.teams[0] = { name: "Dot", about: "Coffee bag labels", agents: ["q"] }; }
})();
