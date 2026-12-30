"""Offline TwexAPI Mini pacing benchmark. Run with python tests/benchmark_twex.py.

Exercise the real writer, reservations and rate observer on a disposable
installation. Only time and the provider are simulated. No API key is used.
"""
from datetime import datetime, timedelta
from random import Random
from urllib.error import HTTPError

from docsrc.acquisition import pacing, twex
from docsrc.connectors import archive, rate_limits
from test_twex import TwexTest, NOW


def simulate(minimum_ms: int, jitter_ms: int, minutes: int = 30) -> None:
    case = TwexTest()
    case.setUp()
    try:
        instance = case.configure(enabled=False)["id"]
        archive.set_quota(case.db, "twexapi", NOW, None, 50, plan="mini")
        network, writer = Random(123), Random(1234)
        stop = NOW + timedelta(minutes=minutes)
        sent = accepted = None
        good = limited = recent = 0
        while case.now < stop:
            rate = rate_limits.limits(case.db, "twexapi", case.now)
            case.now = datetime.fromisoformat(rate["next_at"])
            if jitter_ms:
                case.now += timedelta(milliseconds=writer.uniform(1, 30))
            if case.now >= stop:
                break
            # A live lookup takes every tenth slot in a saturated archive queue.
            if (good + limited) % 10 == 9:
                archive.live_attempt(case.db, "twexapi", case.now, instance, track_window=False)
            elif not archive.reserve(case.db, "twexapi", case.now, instance):
                raise AssertionError("unexpected archive deferral")
            gaps = {} if sent is None else {"write_gap_ms": round((case.now - sent).total_seconds() * 1000)}
            sample = pacing.Sample(rate["interval_seconds"], gaps)
            sent = case.now
            arrival = sent + timedelta(milliseconds=40 + network.uniform(0, jitter_ms))
            error = None
            if accepted is not None and arrival - accepted < timedelta(milliseconds=minimum_ms):
                limited += 1
                error = HTTPError(twex.THREAD, 429, "QPS", {}, None)
            else:
                accepted = arrival
                good += 1
                recent += stop - case.now <= timedelta(minutes=10)
            case.now += timedelta(milliseconds=600)
            rate_limits.observe(case.db, "twexapi", case.now, instance, error, sample=sample)
        print(f"{minimum_ms:4} {jitter_ms:4} {good:5} {limited:4} {good/minutes:6.2f} "
              f"{recent/10:6.2f} {rate['interval_seconds']*1000:8.2f}", flush=True)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    print("min  jitter   OK 429s OK/min last10 final_ms")
    for minimum, jitter in [(1000, 0), (1037, 0), (1000, 20), (1000, 60), (1000, 120)]:
        simulate(minimum, jitter)
