"""Exercise real process failures so exit diagnostics survive the dying server."""

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.diagnostics import DiagnosticFormatter
from src.review.service import ReviewService

ROOT = Path(__file__).resolve().parent.parent


def wait_for(predicate, process, directory, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        if process.poll() is not None:
            break
        time.sleep(0.02)
    logs = "\n".join(p.read_text() for p in directory.glob("*.log"))
    pytest.fail(f"Server did not reach expected state (exit={process.poll()}):\n{logs}")


@pytest.fixture
def launch(tmp_path):
    processes = []

    def start(**overrides):
        directory = tmp_path / str(len(processes))
        env = {
            **os.environ,
            "GITBARD_STATE_DIR": str(directory),
            "HOST": "127.0.0.1",
            "PORT": "0",
            "GITBARD_HEARTBEAT_SECONDS": "1",
            "GITBARD_LOG_LEVEL": "INFO",
            **overrides,
        }
        process = subprocess.Popen(
            [sys.executable, "-u", "-m", "src.server"],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        processes.append((process, directory))
        return process, directory

    yield start
    for process, directory in processes:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                marker = directory / "launcher-state.json"
                if marker.exists():
                    try:
                        os.kill(
                            json.loads(marker.read_text())["child_pid"], signal.SIGKILL
                        )
                    except ProcessLookupError:
                        pass


def ready(process, directory):
    path = directory / "service.log"
    wait_for(
        lambda: path.exists() and "Application startup complete" in path.read_text(),
        process,
        directory,
    )
    return json.loads((directory / "launcher-state.json").read_text())["child_pid"]


@pytest.mark.parametrize(
    "shutdown_signal", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]
)
def test_launcher_records_and_forwards_shutdown_signals(launch, shutdown_signal):
    process, directory = launch()
    ready(process, directory)
    os.kill(process.pid, shutdown_signal)
    process.wait(timeout=10)
    state = json.loads((directory / "launcher-state.json").read_text())
    assert state["status"] == "exited"
    assert state["requested_signals"] == [shutdown_signal.name]
    assert (
        f"Launcher received signal={shutdown_signal.name}"
        in (directory / "launcher.log").read_text()
    )
    service = (directory / "service.log").read_text()
    assert f"Server received shutdown signal={shutdown_signal.name}" in service
    assert "Review worker stopped" in service
    assert "Application shutdown complete" in service


def test_launcher_records_sigkill_and_heartbeat_without_server_shutdown(launch):
    process, directory = launch()
    pid = ready(process, directory)
    wait_for(
        lambda: "Heartbeat uptime_seconds=" in (directory / "service.log").read_text(),
        process,
        directory,
    )
    os.kill(pid, signal.SIGUSR1)
    wait_for(
        lambda: "Current thread" in (directory / "crash.log").read_text(),
        process,
        directory,
    )
    os.kill(pid, signal.SIGKILL)
    assert process.wait(timeout=10) == 137
    state = json.loads((directory / "launcher-state.json").read_text())
    assert state["returncode"] == -9
    assert state["exit_signal"] == "SIGKILL"
    assert state["requested_signals"] == []
    assert "exit_signal=SIGKILL" in (directory / "launcher.log").read_text()
    service = (directory / "service.log").read_text()
    assert "worker_alive=True" in service
    assert "Application shutdown complete" not in service


def test_port_conflict_is_recorded_as_failed_startup(launch):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        process, directory = launch(PORT=str(listener.getsockname()[1]))
        assert process.wait(timeout=12) == 1
    state = json.loads((directory / "launcher-state.json").read_text())
    assert state["returncode"] == 1
    assert "address already in use" in (directory / "service.log").read_text()
    assert "address already in use" in (directory / "console.log").read_text()


def test_unfinished_launcher_record_is_reported_on_next_start(launch, tmp_path):
    directory = tmp_path / "0"
    directory.mkdir()
    (directory / "launcher-state.json").write_text(
        json.dumps({"status": "running", "launcher_pid": 999999})
    )
    process, directory = launch()
    ready(process, directory)
    assert (
        "Previous launcher left no exit record"
        in (directory / "launcher.log").read_text()
    )


def test_traceback_formatter_redacts_secrets(monkeypatch):
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", "private-test-token")
    formatter = DiagnosticFormatter()
    try:
        raise RuntimeError("request failed with private-test-token")
    except RuntimeError:
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "Request failed", (), sys.exc_info()
        )
        text = formatter.format(record)
    assert "Traceback" in text
    assert "RuntimeError" in text
    assert "private-test-token" not in text
    assert "[REDACTED]" in text


def test_queue_storage_failure_logs_worker_death(tmp_path, monkeypatch, caplog):
    service = ReviewService(tmp_path)

    def fail():
        raise OSError("queue disk became unavailable")

    monkeypatch.setattr(service.store, "claim", fail)
    with caplog.at_level(logging.INFO), pytest.raises(OSError):
        service._worker()
    assert "Review worker terminated unexpectedly" in caplog.text
    assert "queue disk became unavailable" in caplog.text
    assert "Traceback" in caplog.text


def test_background_failures_and_event_loop_stall_are_persisted(tmp_path):
    script = r"""
import asyncio, logging, threading, time
from pathlib import Path
from types import SimpleNamespace
from src.diagnostics import RuntimeDiagnostics, configure_logging

async def main():
    directory = Path(__import__('os').environ['GITBARD_STATE_DIR'])
    configure_logging(directory)
    reviews = SimpleNamespace(thread=threading.current_thread(), stop_event=threading.Event(), active_run_id='test-run', active_stage='detect')
    diagnostics = RuntimeDiagnostics(directory, reviews)
    diagnostics.start()
    try:
        def fail():
            raise RuntimeError('thread went away')
        thread = threading.Thread(target=fail, name='failing-worker')
        thread.start()
        thread.join()
        asyncio.get_running_loop().call_exception_handler({'message': 'unretrieved task', 'exception': RuntimeError('task went away')})
        time.sleep(3.2)  # Independent heartbeat must still run while the loop is blocked.
    finally:
        await diagnostics.stop()

asyncio.run(main())
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={
            **os.environ,
            "GITBARD_STATE_DIR": str(tmp_path),
            "GITBARD_HEARTBEAT_SECONDS": "1",
        },
        check=True,
        capture_output=True,
        timeout=12,
    )
    service = (tmp_path / "service.log").read_text()
    assert "Uncaught thread exception thread=failing-worker" in service
    assert "thread went away" in service
    assert "Unhandled asyncio exception" in service
    assert "task went away" in service
    assert "Heartbeat detected an unresponsive event loop" in service
    assert "active_run=test-run active_stage=detect" in service
    assert "_heartbeat" in (tmp_path / "crash.log").read_text()


def test_rotation_retains_recent_messages(tmp_path):
    script = r"""
import logging, os
from pathlib import Path
from logging.handlers import RotatingFileHandler
from src.diagnostics import configure_logging
directory = Path(os.environ['GITBARD_STATE_DIR'])
configure_logging(directory)
configure_logging(directory)  # Repeated lifespan setup must not duplicate file handlers.
handlers = [h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)]
assert len(handlers) == 1
handlers[0].maxBytes = 300
for i in range(20):
    logging.info('message number %s', i)
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={**os.environ, "GITBARD_STATE_DIR": str(tmp_path)},
        check=True,
        capture_output=True,
        timeout=5,
    )
    assert (tmp_path / "service.log.1").exists()
    assert len(list(tmp_path.glob("service.log*"))) <= 6
    assert "message number 19" in (tmp_path / "service.log").read_text()
