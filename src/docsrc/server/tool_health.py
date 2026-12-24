"""Bounded local checks for the server-side tools listed by doc doctor."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
import shutil
import sys
from threading import Event, Lock
from time import monotonic

from docsrc.acquisition.transcripts import check_model_files
from docsrc.acquisition.native_io import bounded_stdout, NativeProcessError
from docsrc.core.commands import CoreError
from docsrc.core.doctor import TOOLS

# Feature, Homebrew package, Debian package. No package operations run here.
TOOLS_SETUP = {
    "pdftotext": ("PDF text", "poppler", "poppler-utils"),
    "pdfinfo": ("PDF metadata", "poppler", "poppler-utils"),
    "pdfimages": ("PDF images", "poppler", "poppler-utils"),
    "mutool": ("PDF outlines", "mupdf-tools", "mupdf-tools"),
    "pandoc": ("EPUB and DOCX", "pandoc", "pandoc"),
    "ebook-convert": ("MOBI and AZW3", "--cask calibre", "calibre"),
    "mac-ocr": ("Image text", "", ""),
    "tesseract": ("Image text", "tesseract", "tesseract-ocr"),
    "sips": ("HEIC and TIFF conversion", "", ""),
    "ffmpeg": ("Audio extraction", "ffmpeg", "ffmpeg"),
    "ffprobe": ("Media validation", "ffmpeg", "ffmpeg"),
    "mlx_whisper": ("Local transcription", "", ""),
    "yt-dlp": ("X replays and YouTube", "yt-dlp", "yt-dlp"),
    "codex": ("Codex inference", "--cask codex", ""),
}
FLAGS = {
    "pdftotext": "-v", "pdfinfo": "-v", "pdfimages": "-v", "mutool": "-v",
    "ffmpeg": "-demuxers", "ffprobe": "-demuxers", "mlx_whisper": "--help", "mac-ocr": "--help",
}


def _seconds(name: str, default: int, lower: int, upper: int) -> int:
    raw = os.environ.get(name, str(default))
    if not raw.isdecimal() or len(raw) > 6 or not lower <= int(raw) <= upper:
        raise ValueError(f"{name} must be an integer between {lower} and {upper} seconds")
    return int(raw)


def remedy(tool: str) -> str:
    mac = sys.platform == "darwin"
    if tool == "mlx_whisper":
        extra = "" if mac else " --with 'mlx[cpu]'"
        return f"Install or repair MLX Whisper with uv tool install --force --python 3.12{extra} mlx-whisper"
    if tool == "mac-ocr":
        return "Repair mac-ocr or remove it from the service PATH and install Tesseract with brew install tesseract"
    if tool == "sips":
        return "Restore /usr/bin to the service PATH. macOS supplies sips."
    if tool == "codex":
        return "Install Codex with npm install -g @openai/codex and run codex login as the service user."
    if tool == "yt-dlp":
        return "Install a current version with uv tool install --upgrade yt-dlp or upgrade your existing yt-dlp installation."
    _, brew, deb = TOOLS_SETUP[tool]
    return "Install or repair the package with " + ("brew install " + brew if mac else "sudo apt install " + deb + " on Debian or Ubuntu.")


def probe(tool: str, cancelled: Event, timeout: int = 10) -> str | None:
    if not shutil.which(tool):
        return "Missing from the service PATH"
    args = [tool, FLAGS.get(tool, "--version")]
    if tool == "yt-dlp":
        args[1:1] = ["--ignore-config", "--no-plugin-dirs", "--no-remote-components"]
    try:
        output = bounded_stdout(args, timeout=timeout, limit=128*1024,
                                cancelled=cancelled, env=dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1"))
        if tool in {"ffmpeg", "ffprobe"} and b"mov,mp4" not in output:
            return "MP4 input support unavailable"
        if tool == "mlx_whisper" and not all(flag in output for flag in
                (b"--output-name", b"--output-format", b"--condition-on-previous-text")):
            return "Installed CLI lacks required transcription options"
    except NativeProcessError as exc:
        return f"Startup failed (exit {exc.exit_status})"
    except TimeoutError:
        return "Startup timed out"
    except (CoreError, OSError, ValueError):
        return "Could not run the startup check"
    return None


def check_tools(cancelled: Event, timeout: int = 10) -> dict:
    issues = []
    for tool in TOOLS:
        if cancelled.is_set():
            break
        if tool == "sips" and sys.platform != "darwin":
            continue
        if tool in {"mac-ocr", "tesseract"} and (tool == "mac-ocr") != bool(shutil.which("mac-ocr")):
            continue
        problem = probe(tool, cancelled, timeout)
        if problem:
            issues.append(dict(tool=tool, feature=TOOLS_SETUP[tool][0], problem=problem,
                               remedy=remedy(tool), verify=" ".join([tool, FLAGS.get(tool, "--version")])))
    try:
        check_model_files()
    except (CoreError, ValueError, OSError, RuntimeError):
        issues.append(dict(tool="Whisper model", feature="Local transcription", problem="Missing or invalid model files",
                           remedy="Run doc model prepare as the service user for the default model (1.61 GB). "
                           "For a custom model, check DOCSRC_WHISPER_MODEL points to an absolute directory "
                           "with readable config.json and MLX weights.", verify=None))
    return {"issues": issues, "checked_at": datetime.now(timezone.utc).isoformat()}


class ToolHealth:
    """Share a single check across collections, tabs and HTTP snapshots."""
    def __init__(self) -> None:
        self._ttl = _seconds("DOCSRC_TOOL_CHECK_INTERVAL", 300, 30, 86400)
        self._timeout = _seconds("DOCSRC_TOOL_CHECK_TIMEOUT", 10, 1, 60)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="docsrc-tools")
        self._lock = Lock()
        self._stop = Event()
        self._pending = None
        self._next = 0.0
        self._last = {"issues": [], "checked_at": None}

    def view(self, *, refresh: bool = False) -> dict:
        with self._lock:
            if self._pending and self._pending.done():
                self._last = self._pending.result()
                self._pending = None
            if not self._pending and (refresh or monotonic() >= self._next):
                self._pending = self._pool.submit(check_tools, self._stop, self._timeout)
                self._next = monotonic() + self._ttl
            return {**self._last, "checking": self._pending is not None}

    def close(self) -> None:
        self._stop.set()
        self._pool.shutdown()
