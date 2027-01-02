# A Linux computer as a host for agent teams

For Ubuntu 24.04, on its own or inside Windows with WSL2. What a host does is in [agent-teams-host.md](agent-teams-host.md); the hub
itself does not run here.

## Set it up

As the user the agents will run as (not root):

```bash
curl -fsSLO https://raw.githubusercontent.com/Proton-Designer/agent-infra/main/scripts/setup-linux.sh
bash setup-linux.sh <machine> <hub-url> --dry-run     # says what it would do
bash setup-linux.sh <machine> <hub-url>               # e.g. workbench https://hub.example.ts.net:8443
```

`scripts/setup-linux.sh` is enough on its own: without a checkout beside it, it clones one to `~/agent-infra` (`AGENT_INFRA_DIR`). It
installs the packages, uv (one pinned version, checked against its sum), uv's own Python 3.12 with the hub's packages, and the services. A checkout that is there
is used as it is, never updated, and a `.venv` in it keeps its Python and every package
that `uv.lock` does not name. Packages that the lock names are added, or set to the lock's version: the script lists each one that
changes ("old -> new") before it does so. A `.venv` whose Python does not run is moved aside to `.venv.old-<date>`, never built over;
delete that folder when you don't need it. It may run again at any time and then changes only what is missing.

It cannot do these for you. It lists what is left under NEEDS YOU; do it and run it again:

1. The computer reaches the hub: join it to the tailnet.
2. [Claude Code](https://code.claude.com/docs/en/setup) is installed, and signed in by running `claude` once as this user.
3. The two hub tokens. The script prints the command for the hub's machine and the line that stores each token from a hidden prompt:

| token of | file (0600, its folder 0700) |
|---|---|
| `node-<machine>` | `~/.local/state/agent-hub/node.token` |
| `team-provisioner-<machine>` | `~/.local/state/agent-teams/tokens/team-provisioner` |

## The services

systemd user units, templates in `integrations/systemd/`, installed by `install-units.sh` into `~/.config/systemd/user`:

| unit | what |
|---|---|
| `agent-infra-hub-node.service` | `python -m hub_node`: wakes and team launches |
| `agent-infra-team-supervisor.service` | `python -m hub_teams supervise` |
| `agent-infra-uv-cache.timer` | once a day: uv's cache is pruned, and emptied if need be, when it is over its limit |

The cache is shared by everything that uses uv on the computer. So the timer is installed by itself, with 5 GB, only where the script
installed uv; on a computer that had uv before, the cache is left alone unless you ask: `UV_CACHE_MAX_GB=20 bash setup-linux.sh ...`.
`UV_CACHE_MAX_GB=off` takes the timer away again, also from a computer that got it from an earlier version of the script.

They run from the checkout's own `.venv`, start without a login (linger) and start again 10 seconds after a crash. A stop ends the
service alone: the teams' tmux sessions go on.

```bash
systemctl --user status 'agent-infra-*'
journalctl --user -u agent-infra-team-supervisor.service -f
systemctl --user restart agent-infra-hub-node.service          # after an update of the checkout (git pull, uv sync --frozen --no-dev --inexact)
integrations/systemd/install-units.sh --uninstall              # tokens and teams stay
```

From a shell without a login session (`sudo -u`), set `XDG_RUNTIME_DIR=/run/user/$(id -u)` first.

## WSL2

- **systemd has to be on.** In `/etc/wsl.conf` inside Linux: `[boot]` and under it `systemd=true`. Then `wsl --shutdown` in Windows and open it again.
- **Windows stops an idle Linux, services or not.** Microsoft: "systemd services will NOT keep your WSL instance alive"
  ([source](https://learn.microsoft.com/en-us/windows/wsl/systemd)). Users report that both of these in `%UserProfile%\.wslconfig` keep it
  up, with WSL 2.5.9 ([source](https://github.com/microsoft/WSL/issues/13291)); this is not tried here:

  ```ini
  [general]
  instanceIdleTimeout=-1
  [wsl2]
  vmIdleTimeout=-1
  ```

- After a restart of Windows nothing runs until something opens WSL once (a task at sign-in that runs `wsl.exe -d Ubuntu-24.04 true`).
- The Machines page shows the memory Windows gives to WSL, not the whole computer's.

## Its place and name in the console

A team can be made on every machine whose supervisor reports in; nothing is listed in the code. One whose older supervisor says nothing
about the two services can be picked too, with a note. One
that lacks a service is shown with the reason and cannot be picked. One that may sleep (any but `HUB_ALWAYS_ON_MACHINES`) can be picked
while it is silent, unless its last report named one of them as down: the team starts when it wakes. It goes by its id ("Workbench"); for another name set `HUB_MACHINE_NAME` for the
supervisor: `systemctl --user edit agent-infra-team-supervisor.service`, and there `[Service]` and `Environment="HUB_MACHINE_NAME=My bench"`.

## The Machines page

The fields are those of a Mac, read from `/proc`, `/sys` and `systemctl` (`hub_teams/linux_metrics.py`). Left out when the machine has
nothing to show: the battery, the processor's name on ARM. "Down" lists the two services above; one that waits for its restart counts as down.

## Tests of another machine (off at first)

A machine where tests queue may let another one run them (`hub_teams/jobs.py`, `hub_teams/away.py`). A waiting job keeps its place in
its own queue; whatever comes first counts. A computer that is off, asleep, slow or gone therefore delays nothing, and a red there is
never believed: the job then runs where it waits. Between the two machines there is only the hub, which both supervisors call anyway.

On the machine where tests wait, one setting:

```bash
agent-job away                       # the setting, how many waiting jobs could have gone, and why the others could not
agent-job away practice workbench    # offers nothing, only writes down what it would offer
agent-job away on workbench
agent-job away off                   # at once: what is offered is taken back
```

On the machine that takes them, a clone of its own. The file says that it is made for this; without it the machine takes nothing:

```bash
git clone https://github.com/Proton-Designer/agent-infra ~/agent-infra-jobs
cd ~/agent-infra-jobs && uv sync --frozen && touch .git/agent-jobs
```

Use that clone for nothing else: each job checks out its own commit there, and with a changed or new file in it the machine refuses.

The place for short jobs (one to three test files) comes first: such a job starts there at once when it is free. Only a job that waits, in
the short line or the test line, is offered.

What may go: `pytest` on named test files, of a clean checkout at its top, whose commit is pushed. What stays: everything else, so a
full check, a release, builds, drills, deploys, a shell line (`sh -c`), Docker, browser, serial and macOS tests. `AGENT_JOBS_HERE=1`
keeps one job here. The taking machine gets a commit and test names, never a command, checks both again, and runs them without a hub
token, one at a time, through its own agent-job. A test it cannot run for lack of a tool counts as red.
