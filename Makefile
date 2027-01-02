.PHONY: check static handin screens quick fmt run console-qa
# pytest workers: agent-job tells a heavy job its share of the core budget (10 of 12 cores in all); outside agent-job, 5
WORKERS ?= $(or $(AGENT_JOBS_WORKERS),5)
# the serial stage: tests that drive a real browser run a few side by side (each has its own hub, port and profile), then
# every other serial test, the ones that assert a wall-clock promise, runs alone as before
BROWSER_WORKERS ?= 4
# the longest first (109 s alone), so it does not start late and run on by itself
SLOWEST = tests/console/test_segmented.py
BROWSER_TESTS = $(SLOWEST) $(filter-out $(SLOWEST),$(BROWSER_FILES))
BROWSER_FILES = $(shell grep -rlE --include='test_*.py' 'tests\.console\.browser_page|import browser_page|\bq\.find_browser.' tests | grep -v test_browser_tests_are_serial)
# what `make screens` compares with; empty = the merge-base with main
BASE ?=

# what needs no test run: agent-job runs it before a full check may queue
static:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright
	# the browser part before the long main part (NIGHT-15): it takes minutes, and what only it sees is then red early. make
	# waits for it to end, its browsers closed, before the next line starts
	uv run pytest -q -n $(BROWSER_WORKERS) --dist load --maxschedchunk=1 -m serial $(BROWSER_TESTS)
	# the slowest tests of the long part are named in every check's log: where its time goes
	uv run pytest -q -n $(WORKERS) --dist load -m 'not serial' --durations=80 --durations-min=1
	uv run pytest -q -m serial $(addprefix --ignore=,$(BROWSER_TESTS))
	@python3 hub_teams/jobs.py pass record || true

# before every hand-in, under 2 minutes: every whole-repo guard test (marked `guard`), and lint, format and types of
# everything. The author runs it; a reviewer never has to. It is not the gate: ship uses `make check`.
handin:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright
	uv run pytest -q -n $(WORKERS) -m guard -p no:cacheprovider $$(grep -rl --include='test_*.py' 'mark[.]guard' tests)
	@python3 scripts/screens.py --hint $(BASE) || true

# the browser tests that what this branch changed can touch (all of them when unsure). Run it before a hand-in that changes a screen
screens:
	uv run python scripts/screens.py $(BASE)

# the fast tier while building: lint and types of what changed + the tests that belong to it. NOT the gate: hand-in and ship use `make check`
quick:
	uv run python scripts/quick.py

fmt:
	uv run ruff check --fix .
	uv run ruff format .

run:
	uv run uvicorn hub.app:app --host 127.0.0.1 --port 8700

# repeatable browser QA of the console (dev hub on a free loopback port + headless Edge/Chrome; not part of `check`)
console-qa:
	scripts/console-qa.sh
