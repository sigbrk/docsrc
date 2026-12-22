"""Shared native conversion boundaries, without CLI termination or library writes."""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
import shutil
import subprocess
import time

from dardatech_platform.native_io import (
    NativeOutputLimit, NativeProcessError, bounded_stdout, conversion_budget, _deadline,
)
from docsrc.core.commands import CoreError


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
