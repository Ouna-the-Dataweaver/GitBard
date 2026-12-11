"""Run Uvicorn under a small observer which can record even a SIGKILL exit."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv

from .diagnostics import (
    DiagnosticFormatter,
    configure_logging,
    resource_snapshot,
    state_directory,
)

logger = logging.getLogger(__name__)


def worker(directory):
    import uvicorn

    configure_logging(directory)
    # Uvicorn's default handlers otherwise bypass the persistent root handler.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        log = logging.getLogger(name)
        log.handlers.clear()
        log.propagate = True

    class ObservedServer(uvicorn.Server):
        def handle_exit(self, sig, frame):
            logger.warning(
                "Server received shutdown signal=%s number=%s ppid=%s already_stopping=%s resources=%s",
                signal.Signals(sig).name,
                sig,
                os.getppid(),
                self.should_exit,
                resource_snapshot(),
            )
            # Preserve the graceful shutdown behavior, including a second SIGINT.
            super().handle_exit(sig, frame)

    server = ObservedServer(
        uvicorn.Config(
            "app:app",
            host=os.getenv("HOST", "0.0.0.0"),
            port=int(os.getenv("PORT", "8585")),
            log_config=None,
        )
    )
    # Terminal hangups should leave an explicit record and shut down gracefully.
    signal.signal(signal.SIGHUP, server.handle_exit)
    try:
        logger.info(
            "Server process starting executable=%s host=%s port=%s",
            sys.executable,
            server.config.host,
            server.config.port,
        )
        server.run()
    except KeyboardInterrupt:
        logger.info("Server interrupted should_exit=%s", server.should_exit)
        raise
    except BaseException:
        logger.critical("Server process exited through an exception", exc_info=True)
        raise
    finally:
        logger.info(
            "Server process leaving run loop started=%s should_exit=%s force_exit=%s",
            server.started,
            server.should_exit,
            server.force_exit,
        )


def supervise(directory):
    configure_logging(directory, "launcher.log")
    with (directory / "launcher.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.error(
                "Another GitBard launcher already owns state_dir=%s", directory
            )
            return 1
        marker = directory / "launcher-state.json"
        if marker.exists():
            try:
                previous = json.loads(marker.read_text())
                if previous.get("status") == "running":
                    logger.error(
                        "Previous launcher left no exit record; possible launcher/host termination previous=%s",
                        previous,
                    )
            except (OSError, ValueError):
                logger.exception("Could not read previous launcher state")

        def record(data):
            temporary = marker.with_suffix(".tmp")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as output:
                json.dump(data, output)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(marker)

        received = []
        pending = []
        child = None

        def forward(sig, frame):
            received.append(signal.Signals(sig).name)
            logger.warning(
                "Launcher received signal=%s child_pid=%s",
                received[-1],
                child.pid if child else None,
            )
            if child and child.poll() is None:
                try:
                    child.send_signal(sig)
                except ProcessLookupError:
                    logger.info("Server exited before signal could be forwarded")
            elif child is None:
                pending.append(sig)

        originals = {
            sig: signal.signal(sig, forward)
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        }
        started = time.monotonic()
        state = {
            "status": "running",
            "launcher_pid": os.getpid(),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        try:
            # A separate session lets the observer forward and record terminal signals.
            # Capture raw stderr too: import failures and native crash output matter.
            console_path = directory / "console.log"
            fd = os.open(console_path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
            console = RotatingFileHandler(
                console_path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
            )
            console.setFormatter(DiagnosticFormatter())
            try:
                child = subprocess.Popen(
                    [sys.executable, "-u", "-m", "src.server", "--worker"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )

                def capture_console():
                    try:
                        for line in child.stdout:
                            console.handle(
                                logging.LogRecord(
                                    "gitbard.console",
                                    logging.INFO,
                                    __file__,
                                    0,
                                    line.rstrip("\n"),
                                    (),
                                    None,
                                )
                            )
                    except BaseException:
                        logger.critical("Server console capture failed", exc_info=True)

                reader = threading.Thread(
                    target=capture_console, name="gitbard-console", daemon=True
                )
                reader.start()
                state["child_pid"] = child.pid
                record(state)
                logger.info(
                    "Server launched child_pid=%s ppid=%s cwd=%s host=%s port=%s resources=%s",
                    child.pid,
                    os.getppid(),
                    Path.cwd(),
                    os.getenv("HOST", "0.0.0.0"),
                    os.getenv("PORT", "8585"),
                    resource_snapshot(),
                )
                # If a signal arrived during Popen, forward it now as well.
                for sig in pending:
                    try:
                        child.send_signal(sig)
                    except ProcessLookupError:
                        break
                code = child.wait()
                reader.join(timeout=5)
                if reader.is_alive():
                    logger.warning(
                        "Console pipe still open after server exit; a descendant may have inherited it"
                    )
            finally:
                console.close()
            exit_signal = signal.Signals(-code).name if code < 0 else None
            state.update(
                status="exited",
                returncode=code,
                exit_signal=exit_signal,
                requested_signals=received,
                uptime_seconds=round(time.monotonic() - started, 1),
                exited_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )
            record(state)
            expected = bool(received) and code in (
                0,
                -signal.Signals[received[-1]],
                128 + signal.Signals[received[-1]],
            )
            log = logger.info if expected else logger.error
            log(
                "Server exited child_pid=%s returncode=%s exit_signal=%s requested_signals=%s uptime_seconds=%.1f resources=%s",
                child.pid,
                code,
                exit_signal,
                received,
                time.monotonic() - started,
                resource_snapshot(),
            )
            return 128 - code if code < 0 else code
        except BaseException:
            logger.critical("Launcher failed", exc_info=True)
            if child and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    logger.error(
                        "Server did not stop after launcher failure; killing child_pid=%s",
                        child.pid,
                    )
                    child.kill()
                    child.wait()
            state.update(
                status="launcher_failed",
                child_returncode=child.returncode if child else None,
            )
            record(state)
            raise
        finally:
            for sig, handler in originals.items():
                signal.signal(sig, handler)


def main():
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
    directory = state_directory()
    return worker(directory) if "--worker" in sys.argv else supervise(directory)


if __name__ == "__main__":
    sys.exit(main())
