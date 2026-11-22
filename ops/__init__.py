"""Production operations on the Mini (TASK-026): render launchd plists, check secrets, run the
services, back up hub.db, report health. Standard library only (it must work before `uv sync`
has installed anything else and inside a launchd job with a minimal environment)."""
