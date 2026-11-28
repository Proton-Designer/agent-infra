/* The Rules scope bar: chips open menus (a button, so Enter and Space work), Escape or a click outside closes them, a team in
   the Teams menu shows its roles and members, and the Agents menu can be filtered. Delegated from the document: htmx replaces
   the whole editor after a change. */
(function () {
  "use strict";
  function chips() { return document.querySelectorAll(".r-chip[aria-controls]"); }
  function set(chip, open) {
    var menu = document.getElementById(chip.getAttribute("aria-controls"));
    chip.setAttribute("aria-expanded", open ? "true" : "false");
    if (menu) menu.hidden = !open;
  }
  function closeAll(keep) { Array.prototype.forEach.call(chips(), function (c) { if (c !== keep) set(c, false); }); }
  function showTeam(button) {
    var menu = button.closest(".r-menu");
    Array.prototype.forEach.call(menu.querySelectorAll(".r-teambtn"), function (b) {
      b.classList.toggle("on", b === button);
      b.setAttribute("aria-expanded", b === button ? "true" : "false");
    });
    Array.prototype.forEach.call(menu.querySelectorAll(".r-pane"), function (p) {
      p.hidden = p.getAttribute("data-pane") !== button.getAttribute("data-team");
    });
  }
  function filter(input) {
    var col = input.closest(".r-col"), want = input.value.trim().toLowerCase(), shown = 0;
    Array.prototype.forEach.call(col.querySelectorAll("a[data-layer]"), function (a) {
      var hit = (a.textContent + " " + a.getAttribute("data-layer").slice(6)).toLowerCase().indexOf(want) >= 0;
      a.hidden = !hit;
      if (hit) shown += 1;
    });
    col.querySelector(".r-none").hidden = shown > 0;
  }
  function closest(target, selector) { return target.closest ? target.closest(selector) : null; }
  document.addEventListener("click", function (e) {
    var chip = closest(e.target, ".r-chip[aria-controls]"), team = closest(e.target, ".r-teambtn");
    if (chip) {
      var open = chip.getAttribute("aria-expanded") !== "true";
      closeAll(chip);
      set(chip, open);
    } else if (team) {
      showTeam(team);
    } else if (!closest(e.target, ".r-menu")) {
      closeAll(null);
    }
  });
  document.addEventListener("mouseover", function (e) {
    var team = closest(e.target, ".r-teambtn");
    if (team) showTeam(team);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    var chip = document.querySelector('.r-chip[aria-expanded="true"]');
    if (!chip) return;
    e.preventDefault();
    set(chip, false);
    chip.focus();
  });
  document.addEventListener("input", function (e) {
    if (e.target.classList && e.target.classList.contains("r-filter")) filter(e.target);
  });
})();
