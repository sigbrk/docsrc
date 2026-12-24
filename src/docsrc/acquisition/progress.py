"""Optional phase reporting for an individual acquisition worker."""
from contextvars import ContextVar
from typing import Callable


_reporter: ContextVar[Callable[[str], None] | None] = ContextVar("acquisition_progress", default=None)


def report(phase: str) -> None:
    if reporter := _reporter.get():
        reporter(phase)


def with_progress(work, reporter):
    if reporter is None:
        return work()
    token = _reporter.set(reporter)
    try:
        return work()
    finally:
        _reporter.reset(token)


class CaptureReport:
    """Collect safe acquisition diagnostics alongside ephemeral progress."""
    def __init__(self, update: Callable[[str], None] | None):
        self.update = update or _reporter.get()
        self.phase = "preparing"
        self.issues: list[str] = []

    def __call__(self, phase: str) -> None:
        self.phase = phase
        if self.update:
            self.update(phase)


def report_issue(detail: str) -> None:
    reporter = _reporter.get()
    if isinstance(reporter, CaptureReport):
        reporter.issues.append(detail)
