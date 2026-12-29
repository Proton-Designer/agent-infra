# Running the whole test suite on Linux (a cloud container)

The hub runs on the Mini; its tests do not have to. This is how to run all of them on a Linux machine and how to read the result.

## Set up once

1. Packages (Ubuntu or Debian): `git tmux jq lsof procps nodejs`, Python 3.12 and [uv](https://docs.astral.sh/uv/). `zsh` is optional (the installers ask the login shell first and then look in the usual folders).
2. For a run with nothing left out also:
   - a Chromium-family browser on the PATH under one of the names `google-chrome`, `google-chrome-stable`, `microsoft-edge`, `chromium`, `chromium-browser` (the console's browser tests);
   - a Docker daemon this user may use, or `NEO4J_TEST_URI` and `NEO4J_TEST_PASSWORD` of a disposable Neo4j (the live graph tests **empty that database**).
3. An ordinary user with its own clone. A cloud container usually starts as root. Root is not refused (the tests that take a permission away lay root's power over permission bits down for that moment), but it is not how the hub runs, and a browser will not start its sandbox as root.

```bash
useradd -m -s /bin/bash hubtest && su - hubtest      # only if you are root
git clone <the repository> agent-infra && cd agent-infra
uv sync
```

Behind a proxy that signs traffic itself, uv needs the system's certificates: `export UV_SYSTEM_CERTS=1`.

## Run

```bash
make check                                    # what the Mini runs: lint, types, all tests, then the serial ones
WORKERS=3 make check                          # fewer pytest workers (default 5): about one per free core
HUB_TESTS_STRICT=1 make check                 # the same, and a skip nobody declared fails the run
uv run pytest -q tests/ops/test_ops.py        # one file
```

The temporary folder may be anywhere, `/tmp` included. To put it on another disk: `uv run pytest --basetemp ~/pytest-tmp` (pytest **empties that folder first**, so give it one of its own).

## Read the end of the run

- `macOS only, NOT run on linux (N)`: tests with the mark `macos`. They prove how macOS itself behaves, so only the Mini can answer for them. A green Linux run says nothing about them: run `uv run pytest -m macos` on the Mini as well before you call the tree tested.
- `skipped and not in tests/allowed_skips.txt (N)`: this machine lacks something, usually a browser or Docker. The run is not a full one. With `HUB_TESTS_STRICT=1` it exits 1. Install the tool; do not add the test to the list.
- Neither line and exit 0: every test was run or is a declared skip.

## Writing a test or a script

- A script that needs `plutil`, `stat` or `date` arithmetic uses the helpers in `integrations/launchd/lib.sh` (`plist_lint`, `plist_raw`, `file_mode`, `epoch_today_at`, `epoch_of_start`). On macOS they run the same commands as before. `tests/scripts/test_portable_tools.py` fails when a script goes past them.
- `ps` that reads command lines needs `-ww`; otherwise a `COLUMNS` in the environment cuts them. The same file checks it.
- `@pytest.mark.macos` is only for what macOS alone can prove (libproc, `ps -E`, sips, brew's own paths). A test that merely needs a macOS tool gets a helper or a fake.
- A test that takes a permission away and expects a failure uses the fixture `ordinary_permissions`.
- A test must not depend on what is in `/usr/bin` of the machine: Linux has a real tmux there.
