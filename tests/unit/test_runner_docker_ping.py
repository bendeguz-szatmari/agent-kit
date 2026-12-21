"""runner-exec checks the runner's Docker before gate and build steps (a stopped daemon is not a test failure)."""

from __future__ import annotations

import socket
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentkit.runnerexec import docker_problem


@pytest.fixture
def socket_dir() -> Iterator[Path]:
    # AF_UNIX paths are limited to ~108 bytes; pytest's tmp_path can be longer.
    with tempfile.TemporaryDirectory(prefix="akd") as name:
        yield Path(name)


def serve_once(path: Path, answer: bytes) -> threading.Thread:
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)

    def handle() -> None:
        with server:
            conn, _ = server.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(answer)

    thread = threading.Thread(target=handle, daemon=True)
    thread.start()
    return thread


def test_no_docker_host_or_a_tcp_one_is_not_checked() -> None:
    assert docker_problem({}) == ""
    assert docker_problem({"DOCKER_HOST": "tcp://127.0.0.1:1"}) == ""


def test_a_daemon_that_answers_ping_is_fine(socket_dir: Path) -> None:
    sock = socket_dir / "docker.sock"
    thread = serve_once(sock, b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nOK")

    assert docker_problem({"DOCKER_HOST": f"unix://{sock}"}, timeout_s=5) == ""
    thread.join(5)


def test_a_missing_socket_is_reported(socket_dir: Path) -> None:
    sock = socket_dir / "docker.sock"

    problem = docker_problem({"DOCKER_HOST": f"unix://{sock}"}, timeout_s=1)

    assert problem.startswith(f"docker unreachable at {sock}:")


def test_an_error_answer_is_reported(socket_dir: Path) -> None:
    sock = socket_dir / "docker.sock"
    thread = serve_once(sock, b"HTTP/1.0 500 Internal Server Error\r\n\r\n")

    problem = docker_problem({"DOCKER_HOST": f"unix://{sock}"}, timeout_s=5)

    assert "answered 'HTTP/1.0 500 Internal Server Error'" in problem
    thread.join(5)
