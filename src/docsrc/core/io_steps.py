"""Explicit suspension points between writer-owned mutations and pure I/O.

The offline CLI drives the same steps inline. The service runs only the IO
callable on its bounded worker and resumes the generator on the writer.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Any

from docsrc.acquisition.provider_read import ProviderReads, ProviderPool


@dataclass(frozen=True)
class IO:
    work: Callable[[],Any]
    # Only pure, discardable reads can opt into a writer-side timeout.
    # Timed-out HTTP reads are reaped before reusing the worker.
    deadline: float | None = None
    connector_generation: str | None = None
    # This read can commit a durable cursor/evidence checkpoint before shutdown.
    archive_checkpoint: bool = False


def run_inline(steps, *, provider_reads: bool = False):
    """Drive the same workflow for offline commands."""
    pool=ProviderPool() if provider_reads else None
    try:
        pending=next(steps)
        while True:
            if not isinstance(pending,IO):
                raise TypeError("expected an I/O step")
            try:
                # Offline polls must expire without service writer ticks.
                result=ProviderReads(pending.deadline,pool).run(pending.work) if provider_reads else pending.work()
            except Exception as exc:
                pending=steps.throw(exc)
            else:
                pending=steps.send(result)
    except StopIteration as done:
        return done.value
    finally:
        if pool:
            pool.close()
        steps.close()
