"""compose.yaml and the Dockerfile obey the platform rules (docs/30, CLAUDE.md) without needing
Docker: loopback-only published ports, pinned images, limits, healthchecks, restart policy, no
secrets in the file, Neo4j sized per docs/10 §7."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "compose.yaml").read_text())
SERVICES = COMPOSE["services"]


@pytest.mark.guard
def test_expected_services_exist():
    assert set(SERVICES) == {"hub", "neo4j", "brain-indexer", "brain-mcp"}


@pytest.mark.guard
def test_published_ports_are_loopback_only():
    for name, svc in SERVICES.items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (name, port)
    assert not SERVICES["brain-indexer"].get("ports")  # healthz stays inside the container


@pytest.mark.guard
def test_images_are_pinned_not_latest():
    for name, svc in SERVICES.items():
        image = svc.get("image", "")
        assert image and not image.endswith(":latest") and ":" in image, (name, image)
    assert re.fullmatch(r"neo4j:\d{4}\.\d+\.\d+", SERVICES["neo4j"]["image"])  # exact patch


@pytest.mark.guard
def test_every_service_restarts_and_has_a_memory_limit_and_healthcheck():
    for name, svc in SERVICES.items():
        assert svc["restart"] == "unless-stopped", name
        assert svc.get("mem_limit"), name
        assert svc["healthcheck"]["test"], name


@pytest.mark.guard
def test_neo4j_is_sized_per_the_design_doc():
    neo = SERVICES["neo4j"]
    env = neo["environment"]
    assert neo["mem_limit"] == "1536m"
    assert env["NEO4J_server_memory_heap_initial__size"] == "512m"
    assert env["NEO4J_server_memory_heap_max__size"] == "512m"
    assert env["NEO4J_server_memory_pagecache_size"] == "512m"
    assert "ExitOnOutOfMemoryError" in env["NEO4J_server_jvm_additional"]
    assert "apoc" in env["NEO4J_PLUGINS"]
    assert set(neo["ports"]) == {"127.0.0.1:7474:7474", "127.0.0.1:7687:7687"}
    assert "${NEO4J_PASSWORD" in env["NEO4J_AUTH"]  # from .env, never a literal


@pytest.mark.guard
def test_brain_services_wait_for_a_healthy_neo4j():
    for name in ("brain-indexer", "brain-mcp"):
        assert SERVICES[name]["depends_on"]["neo4j"]["condition"] == "service_healthy"


@pytest.mark.guard
def test_no_secret_values_in_the_file():
    text = (ROOT / "compose.yaml").read_text()
    assert not re.search(r"ahk_[A-Za-z0-9_-]{10,}", text)  # hub tokens
    assert not re.search(r"(?i)(password|token|secret)\s*[:=]\s*[\"']?[A-Za-z0-9]{12,}", text)
    for name in ("brain-indexer", "brain-mcp"):
        pw = SERVICES[name]["environment"]["BRAIN_NEO4J_PASSWORD"]
        assert pw.startswith("${") and pw.endswith("}")  # interpolated from .env


@pytest.mark.guard
def test_secrets_are_files_under_a_gitignored_directory():
    gitignore = (ROOT / ".gitignore").read_text().splitlines()
    assert "secrets/" in gitignore
    for name, secret in COMPOSE["secrets"].items():
        assert secret["file"].startswith("./secrets/"), name
    used = {s for svc in SERVICES.values() for s in svc.get("secrets", [])}
    assert used == set(COMPOSE["secrets"])  # none defined but unused, none used but undefined


@pytest.mark.guard
def test_secret_paths_referenced_by_services_are_mounted_secrets():
    for name in ("brain-indexer", "brain-mcp", "hub"):
        env = SERVICES[name]["environment"]
        for key, value in env.items():
            if key.endswith("_FILE") or key == "BRAIN_TOKEN_FILE":
                secret_name = Path(str(value)).name
                assert str(value).startswith("/run/secrets/"), (name, key)
                assert secret_name in SERVICES[name]["secrets"], (name, key)


@pytest.mark.guard
def test_brain_mcp_runs_the_factory_with_the_in_container_bind_only():
    cmd = SERVICES["brain-mcp"]["command"]
    assert "--factory" in cmd and "brain.mcp.__main__:build" in cmd
    assert "0.0.0.0" in cmd and SERVICES["brain-mcp"]["ports"] == ["127.0.0.1:8710:8710"]


@pytest.mark.guard
def test_hub_is_told_where_brain_mcp_is_for_revocation():
    env = SERVICES["hub"]["environment"]
    assert env["HUB_BRAIN_MCP_URL"] == "http://brain-mcp:8710"
    assert env["HUB_BRAIN_SERVICE_TOKEN_FILE"] == "/run/secrets/brain_service_token"


@pytest.mark.guard
def test_dockerfile_ships_the_brain_package_and_runs_unprivileged():
    text = (ROOT / "Dockerfile").read_text()
    assert "COPY brain ./brain" in text and "COPY hub ./hub" in text
    assert "USER hub" in text and "/state" in text
    assert not re.search(r"(?im)^FROM\s+\S+:latest", text)


@pytest.mark.guard
def test_every_env_var_compose_uses_is_documented_in_env_example():
    example = (ROOT / ".env.example").read_text()
    for var in (
        "NEO4J_PASSWORD",
        "BRAIN_ROOT_FOLDER_ID",
        "BRAIN_MCP_ALLOWED_HOSTS",
        "HUB_BRAIN_MCP_URL",
    ):
        assert re.search(rf"^{var}=", example, re.M), var
