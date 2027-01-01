"""The drill's Neo4j writes nowhere but in its own folder, and listens on a drill port."""

from __future__ import annotations

from pathlib import Path

from scripts.breakit import rows_neo4j


def test_every_folder_of_the_drills_neo4j_is_its_own(tmp_path: Path) -> None:
    lines = rows_neo4j.conf(tmp_path).splitlines()
    folders = [x.split("=", 1)[1] for x in lines if x.startswith("server.directories.")]
    assert len(folders) == 7 and all(Path(f).is_relative_to(tmp_path) for f in folders)
    assert (
        "server.bolt.listen_address=127.0.0.1:18787" in lines
        and "server.http.enabled=false" in lines
    )
