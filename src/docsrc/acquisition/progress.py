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
