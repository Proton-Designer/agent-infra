# Three concepts for Home

Research and prototypes, nothing here is used by the hub. Open `front.html`, `town.html` or `stream.html` with a double click; "1 item, 7 items, 40 items" at the top sets how much made-up data there is. Every page holds all of Home: what needs you, the line to Jarvis, scratch pad, teams, coming up, AI news and the Claude plan. Answers, Undo, the pad and the lists work on the sample data.

## The three

1. **Front page** (`front.html`). One question at a time in large type, with its answers beside it; the next one takes its place. Below it, what each project did while you were away. No library, no map.
2. **Town** (`town.html`). The map itself: a project is a house, a task a floor, full floors are done, an orange roof waits for you, small figures are agents at work. Needs you, scratch pad, teams and today sit in tabs beside it. Real 3D with three.js.
3. **Stream** (`stream.html`). The day from left to right. Each project flows; what waits for you stands still at "now" with its question right there. Dots are what happened (point at one), dotted lines are work handed from one project to another, the right side is what comes. A small shader with OGL.

## Recommendation: Stream

- It answers the three questions of a morning in one look: what happened, what waits for me, what comes. The other two need a second list for that.
- It shows the depth of the system with real facts (what happened, who is blocked), not with decoration.
- The questions keep the same place and are large to press. All the rest stays plain HTML.
- It costs 32 KB in all, Town costs 156 KB.

Take two things from the others: on a phone, the one-question view of the Front page; and its large type for the opened question. Town is the most striking at first sight, but with 40 projects the houses hide each other and only the first seven have a name. It would fit better as a second view of Work.

Against Stream: it moves all the time (30 pictures per second while it is on screen, none when it is not), and it needs the history of each project, which Home does not load today. If it replaces the present live map, the connections between agents need a new place; the map could move to Agents.

## Measured

`node measure.js` serves the pages with the hub's own Content-Security-Policy and gzip. Chromium, 1280 x 800 and 390 x 844.

| | Front page | Town | Stream |
|---|---|---|---|
| Sent, wide (gzip) | 14 KB | 156 KB | 32 KB |
| Sent, phone | 14 KB | 17 KB | 17 KB |
| Library | none | three.js 0.188.0, MIT, 137 KB | OGL 1.0.11, Unlicense, 14 KB |
| Pictures per second, resting | 0, draws nothing | 0, draws only when it changes | 30, its upper limit |
| Pictures per second, turning, 7 items | - | 37 | - |
| the same with 40 items | - | 28 | - |
| Main thread while resting | 0.1% | 0.1% | 15% |
| Reduced motion | no movement | no movement | one still picture |
| Errors or blocked by the policy | none | none | none |

About 4 KB of each page is the sample data, and about 1 KB the switch and the sheet around it.

**Not measured:** a real graphics card. This machine draws 3D in software, so 28 and 37 are low values and the 15% is a high one; a Mac or an iPhone still has to show its own numbers, and the battery use of Stream. Safari and Firefox were not tried either.

**Load on the Mini:** the drawing runs in the browser. The hub sends files that the browser keeps for good after the first visit (versioned names), and the same page every 30 seconds as now.

## On a phone and with reduced motion

- A phone never fetches a 3D library: Town becomes a row of bars, Stream becomes the same day from top to bottom, both plain HTML.
- With reduced motion, canvases draw one still picture and nothing slides.
- Without WebGL, or if the file does not load, the questions and lists stay usable, because they are HTML and not part of the picture.
- Lists show seven rows, then scroll. At 390 wide nothing is wider than the screen.

## What building it into the hub costs

Jinja, HTMX, no build step and the strict policy fit all three: external files only, no inline style or script, no `eval`. Common to all: Home's present data and routes stay, `_body.html` gets a new order, the answer drawer and the scratch pad are used as they are. HTMX replaces the body every 30 seconds, so a canvas has to stand outside `#hx-root` and read its data from the new body, as the present map does.

| | New | Size of the work |
|---|---|---|
| Front page | template, CSS, about 50 lines of script; the sheet's answers also on the page | small |
| Town | the above for a side column with tabs, three.js vendored, about 110 lines of script; number of tasks per project | medium |
| Stream | template, CSS, OGL vendored, about 110 lines of script; one query for the last hours of each project from `audit_log` (`task.stage`, `task.review.*`; it has an index by time), with a limit | medium. The log holds steps ("moved to review"), not sentences as in the sample; the words need a template per step. Hand-overs between two projects are not recorded as such, so the dotted lines may have to go |

Tests that look at the present order of Home would have to change with it. This is an estimate from reading the code, nothing was built in.

## Libraries looked at

Only the parts a page would use, bundled and minified, gzip in KB.

| Library | Gzip | License | Verdict |
|---|---|---|---|
| three.js 0.188.0 | 137 | MIT | For real 3D. The WebGPU build is 229 |
| OGL 1.0.11 | 14 | Unlicense | For one shader or a simple scene. Used in Stream |
| twgl 7.0.7 / regl 2.1.1 | 25 / 41 | MIT | Larger than OGL for the same use |
| PixiJS 8.24.0 | 158 | MIT | 2D only, and its bundle contains `new Function`, which the policy blocks |
| 3d-force-graph 1.79.1 | 325 | MIT | Already used for the Brain, too heavy for Home |
| Zdog 1.1.3 | 8 | MIT | Flat 3D look on a canvas, no light or depth test |
| Motion 15.1.0 | 3 (mini), 31 (full) | MIT | Not needed: CSS and view transitions do it |
| anime.js 5.1.0 | 17 | MIT | Same |
| GSAP 3.15.1 | not measured | own license, free of charge | Not open source, left out |
| idiomorph 0.9.0 | 4 | 0BSD | Useful: HTMX can then change a page in place, so focus and scrolling stay |
| Turbo 8.0.23 | 26 | MIT | Does the same job as HTMX |
| Alpine 3.17.6 | 20 | MIT | Its normal build contains `new Function`, which the policy blocks |
| Lenis 1.3.32 | 7 | MIT | Changes how scrolling feels, left out |

Built into the browser and used here: view transitions (the answered question gives its place to the next one; where they are missing it changes at once), `text-wrap: balance`, `field-sizing`. View transitions between pages work in Chrome and Edge from 126, Safari from 18.2 and Firefox from 162 (https://caniuse.com/cross-document-view-transitions, checked 2027-01-01). Versions, sizes and licenses come from the npm packages themselves, same day.
