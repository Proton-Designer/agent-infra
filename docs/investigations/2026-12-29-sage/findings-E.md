# Findings E: items 14, 15, 16, 18

Investigator E, 29 Dec 2026, code at 788d60bd. Investigation only: nothing changed, committed or sent.
Marks: **PROVEN** (I ran it or saw the evidence), **READ** (from code or vendor text only), **INFERRED**.

## Summary

| Item | Log says | Status now | Root cause in one line |
|---|---|---|---|
| 14 curtain | fixed | Fixed for its one trigger. The class is open: 5 other ways to be stuck behind the cover, and the fix created a new silent state (Mini uncovered) | The rule "cover up means it can be lifted" is not checked as a rule. Only one of its conditions (Secure Input) is, by the same process that would have to be alive to check it |
| 15 memory, 9 h | needs you | Open. A reboot and closed tabs buy time only | The queue waits without limit on a state the queue cannot end (the kernel's "warn" level), with no deadline, no reduced run, no other place to run, and no alert |
| 16 ULM database | open | Open, cause confirmed in ULM's public code | The three containers are started by a hand-run script with no restart policy; that script also refuses to run again while they exist. Wider: nothing on the Mini declares what must be up beyond 8 launchd jobs |
| 18 silent machine | open | Open. Not an outage: a laptop sleeping | The hub treats every machine as always-on. It has no notion of a machine that is expected to sleep, so sleep is reported as the highest class of outage, also at night |

### The shared cause
All four are one design gap: **a state that only an outside event can end has no deadline, no owner and no independent observer.**

| Where | The state | Who is supposed to notice | Why they cannot |
|---|---|---|---|
| curtain | cover up, cannot be lifted | the curtain's own timer | same process, and one error stops that timer for good |
| agent-job | holding for memory | the job itself, on its stderr | nobody reads it; the hub's wait metric is written only when the job ENDS |
| supervisor | "team-supervisor is down" | the supervisor's own report | a dead supervisor sends no report |
| hub | "the Mini is silent" | the hub, on the Mini | off together; after it returns it says nothing |
| containers | gone after a restart | nobody | not declared anywhere |

Items 1, 6 and 21 look like the same gap from other groups (INFERRED, not checked by me).

---

## Item 18: a machine stopped reporting

### What the record shows (PROVEN; `tests/repro_E/pairs.py`, 90 events read from #ops)
The log describes one event. There are **45 pairs since 18 Dec** (the alarm shipped 17 Dec, 72158672), 29 of them since 23 Dec UTC.

* **The log's "about 35 minutes" is really about 95.** The alert only comes after 60 silent minutes. For the logged one: quiet from about 19:19 CT on 27 Dec, alert 20:19 CT (02:19 UTC), back 20:54 CT.
* Quiet time per incident: shortest 61 min, median 92 min, longest 1,616 min (27 h).
* 18 of 45 recovered within 15 minutes of the alert; six within about a minute.
* **21 of the 44 gaps between incidents are under 0.3 min.** The machine came back, sent reports for at most about 70 s, and went quiet for another hour or more. A person does not use a laptop for a minute; a maintenance wake looks exactly like that.
* 23 of 45 alerts fell between 23:00 and 07:00 Central.
* The machine was quiet for 65% of the 10 days.

### Hypotheses
| Hypothesis | Verdict | Evidence |
|---|---|---|
| Laptop asleep, short DarkWakes give false recoveries | **Best fit** | the one-minute wakes above. Apple DTS confirms user processes run in DarkWake and that there is no API to detect it (developer.apple.com/forums/thread/770517) |
| The Mini (the hub's own machine) was asleep | **Disproved for most incidents, PROVEN** | (a) The hub was busy during the silences: 342 messages (#6513 to #6855) inside the one of 23 Dec, and the daily self-test posted on time inside the 27 h and 25 h ones (21 and 25 Dec, 10:32 UTC). (b) The hub's sweep is `sleep(60)` plus work; between nearby events its tick stays at 60.0 to 60.2 s with no jump (`phase.py`). (b) alone proves little for the very long silences, because the count can be off by a whole tick. I tested this rival because a64631bf (30 Nov) says a Mac napped at 03:30 |
| Hub restarts | Cannot explain it | a restarted hub accepts reports again within seconds, and has a 180 s grace (vitals.py:27) |
| launchd StartInterval not firing in sleep | Does not apply (READ) | the reporter is a KeepAlive process with its own 30 s thread (supervisor.py:1198), not a timer job |
| Network or Tailscale loss on an awake MacBook | Not excluded, cannot explain most | would not give 21 separate one-minute recoveries. Needs `pmset -g log` |
| Supervisor crash | Unlikely | KeepAlive restarts it in 10 s |
| Threshold equal to the wake period | Partly | the 60 min threshold sits in the middle of the sleep-gap spread, so chance decides if a sleep is "an outage" |

That the silent host is the MacBook is **INFERRED, strongly**: the hub knows two hosts and the other was awake. #ops never names the machine, which is itself a defect.

### Root cause chain
1. Trigger: the MacBook sleeps. 2. Mechanism: no reports for 60 min, `vitals.sweep` tells Ayman as `INTERRUPT` from `HUB` (vitals.py:147). 3. `attention.judge` lets that class ring in quiet hours and outside the daily budget, as "a real outage" (attention.py:297). 4. **Root: `machines` has no expected availability. `KNOWN` is two names (service.py:41) and every rule treats a laptop and a server alike.** 5. Why unnoticed: the log line counts one event, and the ops line says "a machine".

DEDUPE-OWNER-ALERTS (item 10, "only real outages skip quiet hours") removed the double push but still classes a sleeping laptop as a real outage. Item 10 is not fully fixed.

### Would a real Mini outage look the same? No, it looks like nothing
* Mini off or no power: the hub is off too. No alert. (READ, and PROVEN for the return)
* After it returns: **no trace.** Test: five hours away, then zero messages.
* Mini supervisor dead while the hub works: silence for 60 min, then a text that says "off, asleep or unreachable", which is impossible, since the hub answering proves the Mini is on. PROVEN at 10 min.
* `services.down` lists `team-supervisor`, but the supervisor itself sends that list. It can never report itself. READ (host_metrics.py:231).
* `scripts/heartbeat.sh` is off until a URL is set. Its ntfy half runs on the Mini, so it covers a dead hub, not a dead Mini. Only an off-site check (item 21) covers that.

### Variants
| Variant | Result | Basis |
|---|---|---|
| MacBook asleep, lid closed | affected: false outage, also at 02:29 | PROVEN |
| Hourly DarkWakes for 8 h | affected: 15 lines in #ops for one night | PROVEN |
| Mini off, hub off | affected: never told, not even afterwards | PROVEN / READ |
| Mini supervisor dead | affected: 60 min late, wrong text | PROVEN |
| New third machine | affected: becomes an always-on server by default | READ |
| Cloud agents, claude.ai, ChatGPT, Gemini, voice | safe: no machine report. Their silence is item 1's subject | READ |
| MacBook awake, tailnet down | same alert, same words: the hub cannot tell | READ |
| Hub restart under 180 s | safe | existing test |
| Mini sleeps while the hub process lives | affected: grace covers a process start only, so the first sweep after waking would accuse every host | READ |

### Effects
Night pushes, so real alarms get ignored; #ops fills up (90 lines since 18 Dec); "Offline" next to a healthy laptop.

### Fix at the root
1. **Declare availability per machine**: `always_on` or `portable`, set by the owner, unknown hosts default to `portable`. New column on `machines` (migration), `KNOWN` moves to data.
2. **Portable:** silence is a state ("asleep since 19:19"), not an incident. Raise it only when work is waiting on that machine (a running team, or a wake that needs it).
3. **Always-on:** alert after 5 min, not 60. If the silent host is the hub's own, say what is true: "the Mini is up, its supervisor is not running".
4. **Reports carry time slept.** `brain/nightly.py:34` already computes it (CLOCK_MONOTONIC_RAW minus CLOCK_UPTIME_RAW). The hub can then say "slept 93 of 95 minutes" as a fact instead of guessing.
5. **Hub notices its own gaps**: store the last sweep time; on a gap over 5 min (start or wake) post one line "hub was away 02:10 to 07:15, Mini restarted: yes/no", and apply the grace.
6. Name the machine in the #ops line.
7. Off-site check for the Mini itself: Ayman's step (item 21).

Files: `hub/machines/{service,vitals}.py`, migration, `hub/messages/system_posts.py`, `hub_teams/host_metrics.py`, `hub/console/machines.py`.
Tests: the five in `test_repro_E_vitals.py`, plus portable with waiting work, unknown host, sweep gap.

**Confidence:** alarm design cause PROVEN. MacBook asleep: INFERRED, high; one command confirms it.

---

## Item 15: tests waited 9 hours

### Why 9 hours
`agent-job` lets the first ticket start only when the kernel level is below 2 (jobs.py, `_wait_turn`: `elif pool == HEAVY and (level := memory_pressure()) >= 2`). There is no limit on that wait. It polls every 0.5 s, so a 9 h wait means the level stayed at warn or worse practically the whole time.

It can, by design of macOS. Apple's kernel source (xnu-12377.1.9, `vm_pageout.c`, `vm_compressor_xnu.h`; the Mini's version may differ):
* warn starts when uncompressed memory falls below **50%** of (uncompressed + compressor);
* it clears only above **60%**. This is a sticky band, not a moment.

As the "free %" that `memory_pressure -Q` shows, by my arithmetic for 16 GB:

| Wired memory | warn starts below | clears only above |
|---|---|---|
| 3 GB | 41% free | 49% |
| 4.5 GB | 36% | 43% |
| 7.5 GB | 27% | 32% |

The log's numbers fit: 34% held, 54% released, 39% inside the band again. (Thresholds READ; the fit is INFERRED, since I do not have the Mini's wired figure.)

**So the hold ends only when someone closes apps or reboots.** Waiting frees nothing: the memory belongs to browser tabs and idle sessions, not to the queue.

### Root cause
Trigger: browser, idle sessions, VM. Mechanism: sticky warn. **Root: an unbounded wait on a condition the queue cannot influence, with no deadline, no fallback and nobody told.** The metric is also a poor question: "is the machine compressing a lot?" instead of "does this job fit?".

### Simulation (`tests/repro_E/queue_sim.py`, synthetic trace shaped like 27 Dec, one job an hour)
| Rule | Longest wait | Waits over 1 h |
|---|---|---|
| today | 8.3 h | 9 of 24 |
| proposed (critical holds; warn runs one reduced job after 20 min) | 0.3 h | 0 |

The trace is my model, not the Mini's record. The real `_wait_turn` on a virtual clock also still holds after 9 h (PROVEN).

### Is the hold rule right?
| Question | Answer | Basis |
|---|---|---|
| Max wait | none | PROVEN |
| Urgent jobs | also held; the check comes before the slot | READ |
| Fairness | first come first served, but a stream of urgent jobs starves ordinary ones, no ageing | READ |
| A hung job | holds its slot for ever: no run limit (`child.wait()`) | READ |
| Visible reason | only the job's stderr. `status` still promises "starts in about 300s" while on hold | PROVEN |
| Alert | none. `waits.jsonl` is written when the job ends, so the hub sees no waiting during it. The overload alert looks at CPU load only; `pressure` is stored and shown but never raised | PROVEN / READ |
| Fallback | none (item 17) | READ |

### A second, worse way to wait for ever (new, PROVEN)
Tickets are files named with a process id in `~/.local/state`, and a ticket counts as live if **any** process has that id. After a reboot or a killed waiter, the id can belong to another program. That ticket is first in line for ever and **blocks the lane at normal memory.** The planned reboot is exactly when this can happen. Before rebooting: check that `~/.local/state/agent-jobs/*.queue` is empty.

### Variants
| Variant | Result | Basis |
|---|---|---|
| Mini 16 GB | affected | PROVEN (logic) |
| Mac with more RAM (MacBook) | same rule and band, reached later; there it also sleeps mid-job | READ |
| Linux host or cloud | opposite failure: the sysctl is missing, level always reads 1, so it never holds | PROVEN (returns 1 on this Linux machine) |
| Machine with 8 cores | 10 workers on 8 cores: the budget is fixed at 10, not read from the machine | PROVEN |
| Deploy lane | not held | existing test |
| Agent without agent-job (raw pytest) | skips the queue | READ |
| Cloud agents, connectors | not affected | READ |

### What grows by design
* Colima VM: a fixed size taken from the Mac, now 2 GB. Whether it returns unused memory is unknown.
* Idle Claude sessions and test workers (up to 5 per slot, no memory budget per job).
* "4.5 GB of file-tracking memory": **unknown.** Kernel file caches grow with files touched, and many worktrees and `node_modules` would do that, but I cannot show it from here. Commands below.

### Fix at the root
One mechanism in `hub_teams/jobs.py`: **a hold is a lease with a deadline.**
1. Critical holds, but is reported like any other wait (point 3), so it is never silent. Warn holds at most 20 min (setting), then the job runs alone with 2 workers, or goes to the cloud runner when item 17 exists.
2. Decide by fit: free memory against the lane's measured peak (record peak RSS next to the durations).
3. Write the wait when it STARTS, with its reason. The supervisor reports the oldest wait and reason; the hub tells the **team lead** at 30 min, and Ayman only at 2 h, once, naming the top 3 memory users.
4. Ticket identity = pid + process start time + boot id. Drop anything else.
5. Run limit per lane. Ageing: an ordinary job older than 1 h counts as urgent.
6. Level on Linux from `/proc/pressure/memory` or MemAvailable; cores from `os.cpu_count() - 2`.

Tests: the six in `test_repro_E_jobs.py`, plus urgent under hold, ageing, hung job.
Ayman's own step: the reboot and closing tabs. **They treat the symptom:** the band is re-entered when the tabs come back, as already happened (39%).

**Confidence:** unbounded hold PROVEN. That warn lasted all 9 h: INFERRED, high.

---

## Item 16: ULM's database after a Colima restart

### Cause (from the public repo `ultimate-learning-machine`, becbb6c, cloned without sign-in)
`scripts/local-stack/start.sh` creates `ulm-ls-db`, `ulm-ls-auth`, `ulm-ls-rest` with plain `docker run -d`. **None has `--restart`**; Docker's default is "no". That these are the log's three containers is INFERRED: same count, and one is a sign-in service that needs the database first.

Two more traps in the same script (READ):
* It refuses to run while the containers exist and points to `stop.sh`, which **deletes** them. The database has no named volume, so its data is in effect lost with it. After a Colima restart there is no scripted way back, hence the hand start.
* The gateway and the app are plain processes on the Mac. They survive a Colima restart but **not a Mac reboot**, so a restart policy alone would bring back half a stack.

### Reproduced (PROVEN, `tests/repro_E/restart_policy.sh`, private Docker 29.10.2 on Linux, stand-in containers, "database" not ready when "sign-in" starts)
| Policy | Daemon stop | Up before | Up 15 s after |
|---|---|---|---|
| none | clean | db auth rest | **nothing** |
| none | killed | db auth rest | **nothing** |
| unless-stopped | clean | db auth rest | all three, sign-in after 2 retries |
| unless-stopped | killed | db auth rest | all three, sign-in after 2 retries |

So the start order needs no extra tool: retries solve it. Not tested: Colima itself and the real GoTrue image.

### Proposal for the ULM lead (text to pass on)
> 1. Add `--restart unless-stopped` to the three `docker run` lines in `scripts/local-stack/start.sh`.
> 2. Add `start.sh --resume`: if the containers exist, `docker start` the database, wait for `pg_isready`, start sign-in and API, then restart the gateway and the app if their saved process is gone. Delete nothing.
> 3. Give the database a named volume, so `stop.sh` keeps data unless `--wipe` is passed.
> 4. Containers that already exist: `docker update --restart unless-stopped ulm-ls-db ulm-ls-auth ulm-ls-rest`.
> 5. If the stack is only needed now and then, prefer `--resume` without point 1: it saves memory on a Mac that is short of it.

### The general cause: is anything declaring what must be up?
* Partly: `CORE_SERVICES` (host_metrics.py) lists 8 launchd jobs on the Mini and 2 on the MacBook, with a "service down" alert after 5 min. Good, but **launchd only**. Colima, containers and team stacks are not listed anywhere (searched the repo).
* **Is Colima started at login? Unknown.** Nothing in our repo does it. If it is not, the reboot planned in item 15 leaves it off, and our live graph tests then **skip** instead of failing (`tests/docker_env.py`), so a green check proves less than it seems.
* Nothing runs after a real reboot. `drill-restart.sh` simulates one and does not cover Colima. With FileVault the Mini waits for a login first (production.md).
* Our own `compose.yaml` has `restart: unless-stopped` on all four services, so it would come back. `depends_on: service_healthy` applies when compose starts things, not on a daemon restart (READ); the restart policy covers that. It is not what production runs today.

### Variants
| Variant | Result |
|---|---|
| Colima restart | affected, PROVEN for the policy |
| VM crash | same, PROVEN |
| Mac reboot | affected more: gateway, app and maybe Colima too, READ |
| Second stack (`ULM_LS_SUFFIX`) | same script, same gap, READ |
| MacBook or a new machine | same script, same gap, READ |
| Our compose.yaml | safe, READ |
| Our native launchd services | safe after login, READ |
| `ULM` repo (the other one) | no local container stack found, READ |

### Fix at the root
One declared list per machine, extending `CORE_SERVICES`: name, kind (launchd, container, URL), owner agent, `always` or `on_demand`. The supervisor already reports every 30 s, so it checks the list and the existing 5-minute alert goes to the **owner agent**. After a boot (uptime went back) it posts one line: "Mini restarted 07:12, 9 of 10 back, missing: colima (owner: lead)".

**Confidence:** missing policy PROVEN in code and by reproduction. Colima autostart UNKNOWN.

---

## Item 14: the curtain

macOS behaviour cannot be run here. I ran the real `curtain.lua` against the repo's fake Hammerspoon and read vendor text.

### Status
The logged case is fixed: no arming under Secure Input, lift within 3 s (the existing tests pass; race while arming is covered by the poll). **It is not a general dead-man release.** It watches one condition, inside the process it guards.

### Root cause
The curtain's promise is "if the cover is up, the person can lift it". That needs: the tap receives keys, the keys map to the passphrase, and the program is alive. 1b73068f added a check for one of these. Nobody checks the promise itself.

### Ways to be stuck or exposed
| Way | Covered by the release? | Basis |
|---|---|---|
| Secure Input on, or turned on while arming | yes, within 3 s | existing tests |
| Accessibility revoked, tap dead while up | **no**: cover stays, passphrase never read | PROVEN |
| Tap dead before arming | **no**: it arms anyway | PROVEN |
| Accessibility revoked on current macOS | worse: a developer report says all keyboard and mouse input can hang until a restart; Apple asked for a log, no fix stated (developer.apple.com/forums/thread/844416) | READ |
| Caps Lock on, or another keyboard layout (e.g. Arabic) | **no**: right keys, wrong characters | PROVEN |
| One failed `ioreg` call while memory is short | **no**: `hs.timer.doEvery` stops for good after a callback error (Hammerspoon docs), so the Secure Input watch is gone until reload. Links to item 15 | PROVEN with that rule applied by hand |
| Hammerspoon hangs | **no**: cover stays and `curtain off` is not processed either. `killall Hammerspoon` over SSH is the way out | READ |
| Hammerspoon crashes or quits | not stuck, but **uncovered**; it starts again only at login, nobody told | READ |
| Other remote tools (not Apple Screen Sharing), Universal Control | keys pass through and never count as the passphrase; use `curtain off` | READ / INFERRED |
| Apple Screen Sharing | works | READ (b5549fb7) |
| External keyboard | works: same source id | READ |
| Screen lock, password or Touch ID prompt | likely lifts, since a password field holds Secure Input; a Touch ID prompt alone does not | INFERRED |
| Second user session | the cover belongs to one session; the other is not covered | INFERRED |

**The CLI hides failures (PROVEN).** `curtain off` exits 0 and prints `"active":true` when nothing lifted. `curtain status` prints a state file from a dead Hammerspoon as if current.

### The fix moved the problem
If an app holds Secure Input for hours, the Mini now stays **uncovered** for hours, and only `curtain status` shows it (PROVEN: 9 h, no notice). Before: locked out. Now: open, unlocked, with agents signed in.

"Edge" remains unproven, and cannot be proven this way: the process id macOS gives is of the front app when a background app holds it (openradar 48953777), and Apple DTS says there is no better way to find the holder (developer.apple.com/forums/thread/726353). Only quitting apps one at a time finds it.

### Fix at the root
1. One function `canLift()`: passphrase loaded, tap enabled, no Secure Input. Checked before arming and every 3 s; false means lift.
2. Match by **physical key** as well as by character, so layout and Caps Lock do not matter.
3. Timers created with `continueOnError = true`, and unreadable state counts as "cannot lift".
4. **A watchdog outside Hammerspoon** (small launchd job): state older than 45 s while the cover is up means quit Hammerspoon and start it again. This is what covers hangs and crashes.
5. `off` and `status` exit non-zero on "still up" or "state is stale".
6. Uncovered for 30 min because of Secure Input: one notice.

Ayman's own steps: keep Accessibility on for Hammerspoon; **use `curtain off` before changing that permission**; decide whether "uncovered" should alert.

**Confidence:** gaps in our code PROVEN; macOS behaviour READ or INFERRED.

---

## Reproductions
Worktree `/home/user/inv-E`, uncommitted. Each test asserts what should hold, so a failure is a gap on current main.

```
uv run pytest -q tests/test_repro_E_curtain.py tests/test_repro_E_jobs.py tests/test_repro_E_vitals.py \
                 tests/mac_control/test_curtain.py tests/machines/test_vitals.py
19 failed, 22 passed in 11.31s
```
* All 19 failures are mine: curtain 8, jobs 6, vitals 5. The 22 passes are the two existing files and one control test.
* Two are weaker: the "tell someone" curtain test and the Linux pressure test check source text, not behaviour.
* Mistakes I corrected: a vitals test first passed only because attention is off in tests; the container test needed three tries before start order was really exercised.

Scripts: `tests/repro_E/pairs.py`, `phase.py`, `queue_sim.py`, `restart_policy.sh <empty dir>` (starts its own Docker daemon; it was stopped and removed).

## Needed from the Mini (all read-only)
| For | Command |
|---|---|
| 18, on the MacBook | `pmset -g log \| grep -E "DarkWake\|Entering Sleep\|Wake from"` for 27 Dec 19:00-21:00 CT; `pmset -g custom` |
| 18, on the Mini | `pmset -g custom` (is sleep 0?), and which host the silent notices name |
| 15 | `~/.local/state/agent-jobs/waits.jsonl` for 27 Dec; `ls ~/.local/state/agent-jobs/*.queue`; `vm_stat`; `sysctl kern.memorystatus_vm_pressure_level kern.maxvnodes kern.num_vnodes`; `sudo zprint -d` for the 4.5 GB |
| 16 | `docker inspect -f '{{.Name}} {{.HostConfig.RestartPolicy.Name}}' $(docker ps -aq)`; `brew services list` (is colima listed?) |
| 14 | `curtain status`; after one deliberate test, whether the tap reads as disabled when Accessibility is off (**only with SSH open**, see the hang above) |

## Order I would fix in
1. Before the planned reboot: empty the queue folder, check Colima autostart.
2. agent-job deadline and ticket identity (15).
3. Machine availability and hub gap line (18): stops night pushes.
4. Curtain `canLift()` and outside watchdog (14).
5. Declared services list (16), then pass the proposal to the ULM lead.
