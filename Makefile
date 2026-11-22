.PHONY: check fmt run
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
