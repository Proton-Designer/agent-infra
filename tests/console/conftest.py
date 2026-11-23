import pytest  # noqa: E402

from tests.delivery.conftest import hub, live  # noqa: F401  (fixtures)


@pytest.fixture(autouse=True)
def quiet_dod_panel(request, monkeypatch):
    """TASK-070: the Definition-of-done panel reads the real drill/red-team files of whoever runs the tests; every
    console test except tests/console/test_dod.py gets an all-clear view so it neither depends on them nor shows
    the extra needs-you line."""
    if request.module.__name__.endswith("test_dod"):
        return
    from hub.console import dod

    async def calm(db, app_state):
        return {"sections": [], "bad": 0}

    monkeypatch.setattr(dod, "dod_view", calm)
