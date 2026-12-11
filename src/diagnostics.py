"""Persistent diagnostics shared by the application and its launcher."""

from __future__ import annotations

import asyncio
import base64
import faulthandler
import logging
import os
import resource
import signal
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

logger = logging.getLogger(__name__)
LOG_FORMAT = "%(asctime)sZ %(levelname)s pid=%(process)d thread=%(threadName)s %(name)s - %(message)s"


def state_directory() -> Path:
    return Path(
        os.getenv(
            "GITBARD_STATE_DIR",
            str(Path(__file__).resolve().parent.parent / ".gitbard-data"),
        )
    ).resolve()


class DiagnosticFormatter(logging.Formatter):
    converter = time.gmtime

    def __init__(self):
        super().__init__(LOG_FORMAT)
        self.secrets = []
        for key, value in os.environ.items():
            if value and (
                any(
                    word in key.upper()
                    for word in ("TOKEN", "SECRET", "PASSWORD", "API_KEY")
                )
                or key == "GITLAB_PAT"
            ):
                self.secrets.extend(
                    (value, base64.b64encode(f"oauth2:{value}".encode()).decode())
                )
        self.secrets.sort(key=len, reverse=True)

    def format(self, record):
        text = super().format(record)
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        return text


def configure_logging(directory: Path, filename="service.log"):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / filename
    root = logging.getLogger()
    level = os.getenv("GITBARD_LOG_LEVEL", "INFO").upper()
    root.setLevel(level)
    if not any(
        isinstance(h, RotatingFileHandler) and h.baseFilename == str(path.resolve())
        for h in root.handlers
    ):
        # Open with private permissions even when the caller has a permissive umask.
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        handler = RotatingFileHandler(
            path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        root.addHandler(handler)
    if not any(type(h) is logging.StreamHandler for h in root.handlers):
        root.addHandler(logging.StreamHandler())
    formatter = DiagnosticFormatter()
    for handler in root.handlers:
        handler.setFormatter(formatter)


def resource_snapshot() -> dict:
    snapshot = {"max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    try:
        wanted = {"VmRSS", "VmSize", "Threads"}
        for line in Path("/proc/self/status").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in wanted:
                snapshot[key] = value.strip()
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                cgroup = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
                snapshot["cgroup"] = line[3:]
                for name in ("memory.current", "memory.max", "memory.events"):
                    path = cgroup / name
                    if path.exists():
                        snapshot[name] = path.read_text().strip().replace("\n", "; ")
                # A containing slice can impose the memory limit and record OOMs.
                ancestors = []
                for parent in cgroup.parents:
                    if parent == Path("/sys/fs/cgroup"):
                        break
                    limit = parent / "memory.max"
                    events = parent / "memory.events"
                    if limit.exists() and limit.read_text().strip() != "max":
                        ancestors.append(
                            {
                                "path": str(parent),
                                "memory.max": limit.read_text().strip(),
                                "memory.events": events.read_text()
                                .strip()
                                .replace("\n", "; ")
                                if events.exists()
                                else "unavailable",
                            }
                        )
                if ancestors:
                    snapshot["limited_ancestors"] = ancestors
                break
    except OSError:
        # Resource probes are optional and must never take the application down.
        pass
    return snapshot


class RuntimeDiagnostics:
    def __init__(self, directory: Path, reviews):
        self.directory = directory
        self.reviews = reviews
        self.stopped = threading.Event()
        self.started = time.monotonic()
        self.last_tick = self.started
        self.interval = max(1.0, float(os.getenv("GITBARD_HEARTBEAT_SECONDS", "30")))

    def start(self):
        self.loop = asyncio.get_running_loop()
        self.old_async_handler = self.loop.get_exception_handler()
        self.old_sys_hook = sys.excepthook
        self.old_thread_hook = threading.excepthook
        self.was_fault_enabled = faulthandler.is_enabled()
        fd = os.open(
            self.directory / "crash.log", os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600
        )
        self.crash_file = os.fdopen(fd, "a", buffering=1)
        self.crash_file.write(
            f"\nRuntime diagnostics started UTC={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} pid={os.getpid()}\n"
        )
        faulthandler.enable(file=self.crash_file, all_threads=True)
        faulthandler.register(signal.SIGUSR1, file=self.crash_file, all_threads=True)
        sys.excepthook = self._uncaught
        threading.excepthook = self._thread_uncaught
        self.loop.set_exception_handler(self._async_uncaught)
        self.pulse = self.loop.create_task(
            self._pulse(), name="gitbard-event-loop-heartbeat"
        )
        self.thread = threading.Thread(
            target=self._heartbeat, name="gitbard-diagnostics", daemon=True
        )
        self.thread.start()
        logger.info(
            "Runtime diagnostics started ppid=%s cwd=%s state_dir=%s heartbeat_seconds=%s resources=%s",
            os.getppid(),
            Path.cwd(),
            self.directory,
            self.interval,
            resource_snapshot(),
        )

    async def _pulse(self):
        while True:
            self.last_tick = time.monotonic()
            await asyncio.sleep(min(1.0, self.interval / 2))

    def _heartbeat(self):
        try:
            while not self.stopped.wait(self.interval):
                worker_alive = bool(
                    self.reviews.thread and self.reviews.thread.is_alive()
                )
                delay = time.monotonic() - self.last_tick
                log = (
                    logger.info
                    if worker_alive and delay < self.interval * 2
                    else logger.error
                )
                log(
                    "Heartbeat uptime_seconds=%.1f event_loop_delay_seconds=%.1f worker_alive=%s stopping=%s active_run=%s active_stage=%s resources=%s",
                    time.monotonic() - self.started,
                    delay,
                    worker_alive,
                    self.reviews.stop_event.is_set(),
                    self.reviews.active_run_id,
                    self.reviews.active_stage,
                    resource_snapshot(),
                )
                if delay >= self.interval * 2 or not worker_alive:
                    self.dump_threads(
                        "Heartbeat detected an unresponsive event loop or stopped worker"
                    )
        except BaseException:
            logger.critical(
                "Diagnostics heartbeat terminated unexpectedly", exc_info=True
            )

    def dump_threads(self, reason):
        logger.warning(
            "Writing all thread stacks to %s reason=%s",
            self.directory / "crash.log",
            reason,
        )
        faulthandler.dump_traceback(file=self.crash_file, all_threads=True)

    @staticmethod
    def _uncaught(kind, value, traceback):
        logger.critical(
            "Uncaught main-thread exception", exc_info=(kind, value, traceback)
        )

    @staticmethod
    def _thread_uncaught(args):
        logger.critical(
            "Uncaught thread exception thread=%s",
            args.thread.name if args.thread else "unknown",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    @staticmethod
    def _async_uncaught(loop, context):
        exc = context.get("exception")
        logger.error(
            "Unhandled asyncio exception message=%s",
            context.get("message"),
            exc_info=(type(exc), exc, exc.__traceback__) if exc else None,
        )

    async def stop(self):
        self.stopped.set()
        self.pulse.cancel()
        try:
            await self.pulse
        except asyncio.CancelledError:
            pass
        self.thread.join(timeout=2)
        self.loop.set_exception_handler(self.old_async_handler)
        sys.excepthook = self.old_sys_hook
        threading.excepthook = self.old_thread_hook
        faulthandler.unregister(signal.SIGUSR1)
        faulthandler.disable()
        if self.was_fault_enabled:
            faulthandler.enable()
        self.crash_file.close()
        logger.info(
            "Runtime diagnostics stopped uptime_seconds=%.1f resources=%s",
            time.monotonic() - self.started,
            resource_snapshot(),
        )
