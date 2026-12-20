"""Explicit suspension points between writer-owned mutations and pure I/O.

The offline CLI drives the same steps inline. The service runs only the IO
callable on its bounded worker and resumes the generator on the writer.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Any


@dataclass(frozen=True)
class IO:
    work: Callable[[],Any]
    # Only pure, discardable reads can opt into a writer-side timeout.
    # A timed-out thread may still be running after its result is fenced.
    deadline: float | None = None


def run_inline(steps):
    """Drive the same workflow synchronously under offline writer ownership."""
    try:
        pending=next(steps)
        while True:
            if not isinstance(pending,IO):
                raise TypeError("expected an I/O step")
            try:
                result=pending.work()
            except Exception as exc:
                pending=steps.throw(exc)
            else:
                pending=steps.send(result)
    except StopIteration as done:
        return done.value
    finally:
        steps.close()
