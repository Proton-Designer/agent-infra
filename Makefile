.PHONY: check fmt run console-qa
check:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright
	uv run pytest -q

fmt:
	uv run ruff check --fix .
	uv run ruff format .

run:
	uv run uvicorn hub.app:app --host 127.0.0.1 --port 8700

# repeatable browser QA of the console (dev hub on a free loopback port + headless Edge/Chrome; not part of `check`)
console-qa:
	scripts/console-qa.sh
