"""Offline TwexAPI Mini pacing benchmark. Run with python tests/benchmark_twex.py.

Exercise the real writer, reservations and rate observer on a disposable
installation. Only time and the provider are simulated. No API key is used.
The most variable cold start and the 4% noise runs use six paired seeds.
The gap column counts rejections due to arrivals being too close together
after excluding independently injected rejections.
Compare revisions with this same script and the desired src on PYTHONPATH.
"""
from contextvars import Context
from datetime import datetime, timedelta
from heapq import heappop, heappush
from random import Random
from unittest.mock import patch
from urllib.error import HTTPError

from docsrc.acquisition import backend_rates, pacing, twex
from docsrc.connectors import archive, rate_limits
from test_twex import TwexTest, NOW


def simulate(minimum_ms: int, jitter_ms: int, minutes: int = 30, *, seed=0) -> None:
    case = TwexTest()
    case.setUp()
    try:
        instance = case.configure(enabled=False)["id"]
        archive.set_quota(case.db, "twexapi", NOW, None, 50, plan="mini")
        network, writer = Random(123 + seed), Random(1234 + seed)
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
        print(f"{minimum_ms:4} {jitter_ms:6} {seed:4} {good:5} {limited:4} {good/minutes:6.2f} "
              f"{recent/10:6.2f} {rate['interval_seconds']*1000:8.2f}", flush=True)
    finally:
        case.doCleanups()


# Rounded transport times from a busy archive. No source or post data.
LATENCIES_MS = (860, 1250, 1040, 1470, 1330, 2070, 1460, 1170, 610, 790,
                870, 1590, 1910, 1210, 940, 1480, 3400, 1700, 980, 870)


def loaded(chance: float, *, faster=False, minutes=120, seed=0, jitter_ms=0) -> float:
    """Simulate overlapping reads, including responses arriving out of order.

    Start at a previously learned 1.3 s. Reject faster arrivals and inject
    independent 429s. In the faster case the lower bound falls by 20 ms
    after 20 minutes. Only the request path is measured, without Save costs.
    """
    case = TwexTest()
    case.setUp()
    try:
        instance = case.configure(enabled=False)["id"]
        archive.set_quota(case.db, "twexapi", NOW, None, 50, plan="mini")
        with case.db:
            state = rate_limits._state(case.db, "twexapi")
            state["spacing"] = dict(hourly=3600, rejected=59, working=[200, 88, 66, 65, 64, 63, 62, 61, 60])
            rate_limits._record(case.db, "twexapi", instance, state)
        def clock():
            return (case.now - NOW).total_seconds()

        case.enterContext(patch.object(backend_rates, "perf_counter", clock))
        latency, noise = Random(715 + seed), Random(104 + seed)
        network = Random(123 + seed)
        compressed = 0
        stop = NOW + timedelta(minutes=minutes)
        sent = accepted = None
        active = []
        good = limited = recent = count = 0
        while True:
            rate = rate_limits.limits(case.db, "twexapi", case.now)
            start = datetime.fromisoformat(rate["next_at"])
            if active and (len(active) >= rate["concurrency"] or active[0][0] <= start or start >= stop):
                case.now, _, context, slot, sample, error = heappop(active)
                if error:
                    context.run(backend_rates.failed, error)
                context.run(slot.__exit__, None, None, None)
                rate_limits.observe(case.db, "twexapi", case.now, instance, error, sample=sample)
                continue
            if start >= stop:
                break
            case.now = start
            if not archive.reserve(case.db, "twexapi", start, instance):
                raise AssertionError("unexpected archive deferral")
            context = Context()
            slot = pacing.request(case.state, "twexapi", rate)
            sample = context.run(slot.__enter__)
            context.run(backend_rates.dispatched)
            if sent:
                context.run(backend_rates.measured_write, {"write_gap_ms": round((start - sent).total_seconds()*1000)})
            sent = start
            minimum = 1280 if faster and clock() >= 1200 else 1300
            error = None
            # Vary one-way delay within the observed round trip. A later
            # write can arrive too close to a previously delayed request.
            arrival = start + timedelta(milliseconds=network.uniform(0, jitter_ms))
            random_reject = noise.random() < chance
            if random_reject or (accepted and arrival - accepted < timedelta(milliseconds=minimum)):
                compressed += not random_reject
                error = HTTPError(twex.THREAD, 429, "QPS", {}, None)
                limited += 1
            else:
                accepted = arrival
                good += 1
                recent += stop - start <= timedelta(minutes=10)
            count += 1
            end = start + timedelta(milliseconds=latency.choice(LATENCIES_MS))
            heappush(active, (end, count, context, slot, sample, error))
        print(f"{chance:5.1%} {str(faster):6} {jitter_ms:6} {seed:4} {good:5} {limited:4} {compressed:4} {good/minutes:6.2f} "
              f"{recent/10:6.2f} {rate['interval_seconds']*1000:8.2f}", flush=True)
        return good / minutes
    finally:
        case.doCleanups()


if __name__ == "__main__":
    print(" min jitter seed    OK 429s OK/min last10 final_ms")
    for minimum, jitter in [(1000, 0), (1037, 0), (1000, 20), (1000, 60)]:
        simulate(minimum, jitter)
    for seed in range(6):
        simulate(1000, 120, seed=seed)
    print("noise faster jitter seed    OK 429s  gap OK/min last10 final_ms")
    for noise, faster in [(0, False), (.002, False), (0, True), (.002, True)]:
        loaded(noise, faster=faster)
    for jitter in (0, 60):
        rates = [loaded(.04, seed=seed, jitter_ms=jitter) for seed in range(6)]
        print(f"4% noise, {jitter} ms jitter, six runs, mean {sum(rates)/len(rates):.2f} OK/min")
