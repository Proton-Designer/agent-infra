.PHONY: check quick fmt run console-qa
# pytest workers: agent-job tells a heavy job its share of the core budget (10 of 12 cores in all); outside agent-job, 5
WORKERS ?= $(or $(AGENT_JOBS_WORKERS),5)

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright
	uv run pytest -q -n $(WORKERS) --dist load -m 'not serial'
	uv run pytest -q -m serial
	@python3 hub_teams/jobs.py pass record || true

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
