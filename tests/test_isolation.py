"""The test environment ignores a developer's shell variables and `.env` file."""

import os

import pytest

from brain.config import BrainSettings
from hub.config import Settings


def test_a_dotenv_in_the_working_directory_is_ignored(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "BRAIN_NEO4J_PASSWORD_FILE=/nonexistent/secret\nBRAIN_ROOT_FOLDER_ID=from-dotenv\n"
        "HUB_PORT=9999\nHUB_DB_PATH=/etc/should-not-be-used.db\n"
    )
    monkeypatch.chdir(tmp_path)
    assert BrainSettings().root_folder_id == "" and BrainSettings().neo4j_password_file == ""
    assert BrainSettings().neo4j_secret() == ""
    assert Settings().port == 8700 and Settings().db_path == "data/hub.db"


def test_prefixed_variables_are_cleared_but_live_test_variables_survive():
    assert not [
        k
        for k in os.environ
        if (k.startswith(("HUB_", "BRAIN_")) and k != "BRAIN_GOOGLE_SA_KEY_FILE")
        or (k.startswith("NEO4J_") and not k.startswith("NEO4J_TEST_"))
    ]  # the SA key path is pointed at a missing file so a real key is never picked up
    assert os.environ["BRAIN_GOOGLE_SA_KEY_FILE"].startswith("/nonexistent/")


def test_a_test_can_still_set_what_it_needs(monkeypatch):
    monkeypatch.setenv("BRAIN_ROOT_FOLDER_ID", "set-by-the-test")
    assert BrainSettings().root_folder_id == "set-by-the-test"
    with pytest.raises(Exception):  # noqa: B017
        Settings(host="0.0.0.0")
