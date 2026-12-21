"""Shared native conversion boundaries, without CLI termination or library writes."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import hashlib
import logging
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import subprocess
from threading import Event
import time
from typing import Iterator, Mapping

from docsrc.core.commands import CoreError
from docsrc.core.filesystem import MAX_ARTIFACT_BYTES

_deadline: ContextVar[float] = ContextVar("conversion_deadline", default=float("inf"))


@contextmanager
def conversion_budget(seconds: float = 180) -> Iterator[None]:
    token = _deadline.set(min(_deadline.get(), time.monotonic() + seconds))
    try:
        yield
    finally:
        _deadline.reset(token)


def require(cmd: str, hint: str) -> None:
    if shutil.which(cmd) is None:
        raise CoreError(f"extraction requires {cmd}: {hint}")


def log(message: str) -> None:
    logging.getLogger(__name__).debug(message)


def run(argv: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    # The original conversion functions expect the subprocess.run result shape.
    # Respect the enclosing conversion budget. A second hidden 45-second
    # cap broke slow but valid local Pandoc/Calibre/Poppler conversions.
    remaining = _deadline.get()-time.monotonic()
    timeout = min(remaining,180.0)
    if timeout<=0:
        raise TimeoutError("extraction tool timed out")
    output = bounded_stdout([str(arg) for arg in argv],timeout=timeout)
    return subprocess.CompletedProcess(argv, 0, output.decode("utf-8", errors="replace") if capture else None, "")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def vault_rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


class NativeProcessError(CoreError):
    """Bounded stdout is transient diagnostics, never part of the message."""
    def __init__(self,executable: str,exit_status: int,diagnostic_stdout: bytes = b""):
        super().__init__(f"{executable}: extraction tool failed (exit status {exit_status})")
        self.exit_status=exit_status
        self.diagnostic_stdout=diagnostic_stdout


class NativeOutputLimit(CoreError):
    """Report which read boundary was reached without retaining tool output."""
    def __init__(self, output: str, limit_bytes: int):
        super().__init__({
            "stdout": "extraction output exceeds byte budget",
            "diagnostics": "native diagnostic output exceeds byte budget",
            "scratch": "native conversion scratch output exceeds byte budget",
        }[output])
        self.output = output
        self.limit_bytes = limit_bytes


def bounded_stdout(argv: list[str], *, timeout: float = 45, limit: int = MAX_ARTIFACT_BYTES,
                   env: Mapping[str, str] | None = None, cwd: Path | None = None,
                   watch_directory: Path | None = None, file_budget: int = MAX_ARTIFACT_BYTES,
                   input_path: Path | None = None, stderr_path: Path | None = None,
                   input_bytes: bytes | None = None, cancelled: Event | None = None) -> bytes:
    """Read at most limit bytes, enforce a wall-clock deadline, never invoke a shell."""
    deadline = min(time.monotonic() + timeout, _deadline.get())
    if input_bytes is not None and input_path is not None:
        raise ValueError("expected a single input source")

    def wait_interval() -> float:
        if cancelled is not None and cancelled.is_set():
            raise TimeoutError("worker cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("extraction tool timed out")
        return min(remaining, 0.25) if watch_directory is not None or cancelled is not None else remaining

    def check_files() -> None:
        if watch_directory is None:
            return
        total = 0
        with os.scandir(watch_directory) as entries:
            for i, entry in enumerate(entries, 1):
                try:
                    status = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    # Native writers can atomically rename a temporary file.
                    continue
                if i > 64 or not stat.S_ISREG(status.st_mode):
                    raise CoreError("unexpected native conversion scratch output")
                if stderr_path is not None and Path(entry.path) == stderr_path and status.st_size > 256 * 1024:
                    raise NativeOutputLimit("diagnostics", 256 * 1024)
                total += status.st_size
                if total > file_budget:
                    raise NativeOutputLimit("scratch", file_budget)

    check_files()
    pipe = subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL
    with (input_path.open("rb") if input_path is not None else nullcontext(pipe)) as stdin, \
            (stderr_path.open("xb") if stderr_path is not None else nullcontext(subprocess.DEVNULL)) as stderr, \
            subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE,
                             stderr=stderr, start_new_session=True, env=env, cwd=cwd) as process:
        try:
            assert process.stdout is not None
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                if process.stdin is not None:
                    # Even a child stuck before reading its request must be
                    # interruptible. Never block writing a pipe full of input.
                    assert input_bytes is not None
                    pending = memoryview(input_bytes)
                    os.set_blocking(process.stdin.fileno(), False)
                    selector.register(process.stdin, selectors.EVENT_WRITE)
                reading = True
                while reading:
                    ready = selector.select(wait_interval())
                    check_files()
                    for key, _ in ready:
                        if key.fileobj is process.stdin:
                            try:
                                pending = pending[os.write(process.stdin.fileno(), pending):]
                            except BlockingIOError:
                                continue
                            if not pending:
                                selector.unregister(process.stdin)
                                process.stdin.close()
                            continue
                        part = process.stdout.read1(min(65536, limit + 1 - len(output)))
                        if not part:
                            reading = False
                            break
                        output.extend(part)
                        if len(output) > limit:
                            raise NativeOutputLimit("stdout", limit)
            while True:
                try:
                    status = process.wait(timeout=wait_interval())
                    break
                except subprocess.TimeoutExpired:
                    continue
            if status != 0:
                raise NativeProcessError(Path(argv[0]).name,status,bytes(output) if stderr_path is not None else b"")
            check_files()
            return bytes(output)
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
