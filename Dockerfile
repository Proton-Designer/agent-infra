# Agent Hub + Brain image (ARM64 on the Mac Mini). Pin by digest before production:
#   docker buildx imagetools inspect python:3.12-slim-bookworm   (NU-2: needs Docker installed)
FROM ghcr.io/astral-sh/uv:0.13.9 AS uv

FROM python:3.12-slim-bookworm
COPY --from=uv /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH" \
    HUB_DB_PATH=/data/hub.db

WORKDIR /app
# Dependencies first (cached layer); the project itself is not installed (package = false).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY hub ./hub
COPY brain ./brain
# hub imports the shared wording and job rules from hub_teams (standard library only).
COPY hub_teams ./hub_teams
# the console's service rows import ops (standard-library host helpers).
COPY ops ./ops

# Run as an unprivileged user; /data is the volume holding hub.db.
RUN useradd --system --uid 10001 --home /app hub && mkdir /data /state /dismissals && chown hub /data /state /dismissals
USER hub
VOLUME /data
EXPOSE 8700

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8700/healthz', timeout=2).status == 200 else 1)"

# Binds 0.0.0.0 INSIDE the container only; compose publishes it on the host's 127.0.0.1.
CMD ["uvicorn", "hub.app:app", "--host", "0.0.0.0", "--port", "8700"]
