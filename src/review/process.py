from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path


class Cancelled(RuntimeError):
    pass


def run_process(
    args: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    timeout: float = 60,
    max_bytes: int = 8_000_000,
    cancelled: Callable[[], bool] = lambda: False,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Bound output and wall time; terminate the entire child process group."""
    if cancelled():
        raise Cancelled("Review cancelled")
    # Input is small API JSON. A temporary file avoids blocking on a full stdin pipe.
    import tempfile

    with tempfile.TemporaryFile() as input_file:
        if stdin is not None:
            input_file.write(stdin.encode())
            input_file.seek(0)
        process = subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdin=input_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        chunks: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
        total = 0
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as selector:
                for name in chunks:
                    selector.register(
                        getattr(process, name), selectors.EVENT_READ, name
                    )
                while selector.get_map() or process.poll() is None:
                    if cancelled():
                        raise Cancelled("Review cancelled")
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Process exceeded its {timeout:g}s deadline"
                        )
                    for key, _ in selector.select(0.2):
                        data = os.read(key.fd, 65536)
                        if not data:
                            selector.unregister(key.fileobj)
                            continue
                        total += len(data)
                        if total > max_bytes:
                            raise RuntimeError(
                                "Process output exceeded the configured limit"
                            )
                        chunks[key.data].append(data)
                return subprocess.CompletedProcess(
                    args,
                    process.wait(),
                    b"".join(chunks["stdout"]).decode("utf-8", errors="replace"),
                    b"".join(chunks["stderr"]).decode("utf-8", errors="replace"),
                )
        except Exception as exc:
            exc.stdout = b"".join(chunks["stdout"]).decode("utf-8", errors="replace")
            exc.stderr = b"".join(chunks["stderr"]).decode("utf-8", errors="replace")
            raise
        finally:
            # Even an exited parent can leave a server or tool subprocess behind.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            process.stdout.close()
            process.stderr.close()
