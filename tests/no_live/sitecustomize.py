"""No test may reach a service that really runs on this machine: it would change something real, or pass on one machine and fail on another.

tests/conftest.py closes their ports in the test's own process. A Python that a test starts is closed too when this folder is on its
PYTHONPATH: Python runs a module of this name at its start. Nothing outside the tests has it there."""

import errno
import os
import socket

# hub, brain-mcp, indexer, public endpoint, Neo4j, Ollama. tests/test_isolation.py keeps the list whole
LIVE_PORTS = frozenset({7474, 7687, 8700, 8710, 8711, 8720, 11434})


def _live(sock, address):
    if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple):
        return False
    host, port = str(address[0]), address[1]
    test_db = os.environ.get("NEO4J_TEST_URI", "")  # a disposable one may use the usual port
    return (
        port in LIVE_PORTS
        and (host == "localhost" or host.startswith("127.") or host in ("::1", "0.0.0.0"))
        and not test_db.endswith(f":{port}")
    )


def closed(connect, connect_ex):
    """Both ways to connect a socket, refusing those ports as a machine does where nothing runs."""

    def refuse(sock, address):
        if _live(sock, address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "a live service: closed to tests")
        return connect(sock, address)

    def refuse_ex(sock, address):
        return errno.ECONNREFUSED if _live(sock, address) else connect_ex(sock, address)

    return refuse, refuse_ex


if __name__ == "sitecustomize":
    socket.socket.connect, socket.socket.connect_ex = closed(
        socket.socket.connect, socket.socket.connect_ex
    )
