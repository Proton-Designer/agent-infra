# hub

Dev: `uv sync` installs deps; `cp .env.example .env` for config (HUB_* vars).
`make run` serves on 127.0.0.1:8700 (`GET /healthz`: it answers; `GET /readyz`: it is at work); `make check` runs ruff, pyright and pytest.
`make fmt` auto-fixes lint and formatting.
