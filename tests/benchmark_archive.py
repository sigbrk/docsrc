"""Offline comparison of archive scheduling, with disposable SQLite checkpoints.

Run on both revisions with the same script, e.g. PYTHONPATH=src
python tests/benchmark_archive.py --requests 360 --seeds 8 --workers 3

Use --minutes instead to compare fixed time windows. With a fixed number of
requests, measure until the last response and pair injected 429s by attempt.
The real archive generator decides which work can start. A simulated writer
and clock replace wall time, transport, media and disk writes. No live polls.
Each simulated search returns 20 posts. Thread and search times are resampled
separately. Apply independent uniform one-way delay to arrival times, a
hypothetical 1.3 s arrival limit, 4% unrelated 429s and another 8% of draws
for search 503s. These are assumptions for testing sensitivity. Idle seconds
per minute measure time beyond spacing between starts with no HTTP in flight,
including cooldowns. Posts count commits before the dispatch loop stops.
"""
import argparse
from contextlib import contextmanager
from contextvars import Context
from datetime import datetime, timedelta
from heapq import heappop, heappush
import json
from multiprocessing import Pool
from random import Random
from statistics import mean
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from benchmark_twex import learned_spacing
from test_twex import TwexTest, LOCAL_OWNER, tweet
from docsrc.acquisition import backend_rates, pacing, twex
from docsrc.connectors import archive, rate_limits
from docsrc.core import file_work

THREAD_MS = (715, 1065, 893, 1285, 984, 857, 857, 880, 994, 1627, 1060, 986, 1491, 1198, 1070)
SEARCH_MS = (9511, 5296, 7191, 13666)
PROVIDER = "twexapi"


def simulate(args):
    seed, minutes, slow, jitter, trace, attempts = args
    case = TwexTest()
    case.setUp()
    try:
        case.balance = 800000
        case.start_buffered_search(hybrid=False, width=6)
        db = case.db
        case.now += timedelta(seconds=10)
        archive.set_quota(db, PROVIDER, case.now, None, 50, plan="mini")
        with db:
            learned = learned_spacing(rate_limits.policy(PROVIDER), 3600, 1530, False)
            learned.update(probe_windows=4, steady=89)
            rate_limits._record(db, PROVIDER, case.stalled["id"], dict(rate_limits._state(db, PROVIDER), spacing=learned))

        epoch = case.now
        now = 0.
        stop = minutes * 60 if not attempts else float("inf")
        reads, errors, network, media, saves = (Random(seed + k) for k in (715, 104, 123, 975, 409))
        active = []
        events = []
        pages = {}
        serial = 0
        target = 0.
        last = accepted = last_search = None
        excess = idle = last_finish = 0.
        saved = 0
        latency = 0.
        slot = None
        request = pacing.request

        @contextmanager
        def deferred_exit(*a, **kw):
            nonlocal slot, target
            if "activity" not in kw:  # nested TwexAPI request
                with request(*a, **kw) as sample:
                    yield sample
                return
            slot = request(*a, **kw)
            sample = slot.__enter__()
            target = sample.interval_seconds
            yield sample  # the virtual worker releases the slot at completion

        def read(url, *a, **kw):
            nonlocal last, last_search, accepted, latency, excess, idle, last_finish
            assert url in (twex.SEARCH, twex.THREAD)
            search = url == twex.SEARCH
            if search:
                assert last_search is None or now - last_search >= 5 - 1e-6
                last_search = now
                latency = reads.choice(SEARCH_MS) * (1 if slow else .6) / 1000
            else:
                latency = reads.choice(THREAD_MS) * (1.6 if slow else .95) / 1000
            backend_rates.dispatched()
            backend_rates.measured_latency(latency)
            if last is not None:
                assert now - last >= target - 1e-6
                excess += max(0, now - last - target)
                idle += max(0, now - max(last_finish, last + target))
                backend_rates.measured_write({"write_gap_ms": round(1000 * (now - last))})
            last_finish = max(last_finish, now + latency)
            arrival = now + network.uniform(0, jitter) / 1000
            draw = errors.random()
            if draw < .04:
                reason = "random"
            elif accepted is not None and arrival - accepted < 1.3:
                reason = "gap"
            elif search and draw < .12:
                reason = "503"
            else:
                reason = "ok"
            if reason in ("503", "ok"):
                accepted = arrival
            if trace:
                print(round(now, 3), "search" if search else "thread", reason, round(latency, 3),
                      round(now - last, 3) if last else "-", saved, flush=True)
            events.append((now, latency, reason))
            last = now
            if reason != "ok":
                failure = HTTPError(url, 503 if reason == "503" else 429, reason, {}, None)
                backend_rates.failed(failure)
                raise failure
            if search:
                page = int(kw["json_body"].get("next_cursor") or "0")
                rows = [tweet(str(900000 - page * 20 - i)) for i in range(20)]
                pages.update((row["tweet_id"], row) for row in rows)
                return json.dumps(dict(data=rows, has_next_page=True, next_cursor=str(page + 1))).encode()
            return json.dumps({"data": [pages[kw["json_body"]["tweet_id"]]]}).encode()

        def save(*a, **kw):
            nonlocal now, saved
            now += saves.uniform(.58, 1.18)
            case.now = epoch + timedelta(seconds=now)
            saved += 1
            return SimpleNamespace(status="saved")

        def clock():
            return now

        case.enterContext(patch.dict(pacing._slots, {}, clear=True))
        case.enterContext(patch.dict(backend_rates._loads, {}, clear=True))
        case.enterContext(patch.object(pacing, "time", SimpleNamespace(monotonic=clock)))
        case.enterContext(patch.object(archive, "time", SimpleNamespace(monotonic=clock)))
        case.enterContext(patch.object(backend_rates, "perf_counter", clock))
        case.enterContext(patch.object(pacing, "request", deferred_exit))
        case.enterContext(patch.object(twex.network, "fetch", read))
        case.enterContext(patch.object(case.s.library, "save", save))
        files = file_work.FileWork()
        case.addCleanup(files.close)
        token = file_work.current.set(files)
        case.addCleanup(file_work.current.reset, token)

        def enqueue(steps, io):
            nonlocal serial, slot, latency
            slot = None
            latency = 0.
            ctx = Context()
            try:
                result = ctx.run(io.work)
            except HTTPError as error:
                result = error
            if not io.archive_checkpoint:
                latency = .02
                if result[0] in ("packet", "focal_packet") and media.random() < .3:
                    latency += media.uniform(.4, 1.1)
            serial += 1
            heappush(active, (now + latency, serial, steps, result, ctx, slot))

        waiting = []
        while now < stop and (not attempts or len(events) < attempts):
            case.now = epoch + timedelta(seconds=now)
            if attempts and now - (last or 0) > 3600:
                raise RuntimeError("archive made no request for a simulated hour")
            if active and active[0][0] <= now:
                _, _, steps, result, ctx, done = heappop(active)
                if done:
                    ctx.run(done.__exit__, None, None, None)
                try:
                    more = steps.throw(result) if isinstance(result, Exception) else steps.send(result)
                except StopIteration:
                    pass
                else:
                    # Small fixture packets need no off-writer file preparation.
                    assert not isinstance(more, file_work.FileIO)
                    interval = rate_limits.limits(db, PROVIDER, case.now)["interval_seconds"]
                    timeout = min(case.s.archives.save_seconds[PROVIDER], interval)
                    waiting.append((now + timeout, steps))
                    waiting.sort(key=lambda w: w[0])
                now += .012
                continue
            if waiting and waiting[0][0] <= now:
                _, steps = waiting.pop(0)
                try:
                    steps.send(True)
                except StopIteration:
                    continue
                raise AssertionError("unexpected additional save suspension")
            rate = rate_limits.limits(db, PROVIDER, case.now)
            # The service also has one lookahead lane. It still needs a
            # provider slot for HTTP, even if another lane is saving locally.
            busy = len(active) + len(waiting)
            if busy <= rate["concurrency"]:
                steps = case.s.archives.run_step(LOCAL_OWNER, backend=PROVIDER,
                                                 lookahead_only=busy == rate["concurrency"], include_view=False)
                try:
                    io = next(steps)
                except StopIteration as finished:
                    if finished.value:
                        now += .012
                        continue
                else:
                    now += .02
                    enqueue(steps, io)
                    if slot:
                        waiting = [(now, s) for _, s in waiting]
                    continue
            gate = (datetime.fromisoformat(rate["next_at"]) - epoch).total_seconds()
            deadlines = [now + 1]
            if gate > now + 1e-6:
                deadlines.append(gate)
            if active:
                deadlines.append(active[0][0])
            if waiting:
                deadlines.append(waiting[0][0])
            now = min(deadlines)

        for _, _, steps, _, ctx, done in active:
            if done:
                ctx.run(done.__exit__, None, None, None)
            steps.close()
        for _, steps in waiting:
            steps.close()
        assert last_search is not None
        if attempts:
            stop = last_finish
            minutes = stop / 60
        completed = [(delay, reason) for t, delay, reason in events if t + delay <= stop]
        successes = [delay for delay, reason in completed if reason == "ok"]
        return (len(successes) / minutes, sum(r in ("random", "gap") for _, r in completed),
                sum(r == "gap" for _, r in completed), saved / minutes, mean(successes) if successes else 0,
                excess / minutes, idle / minutes, len(completed), minutes)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    length = parser.add_mutually_exclusive_group()
    length.add_argument("--minutes", type=int, default=10)
    length.add_argument("--requests", type=int)
    parser.add_argument("--seeds", type=int, default=8)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--trace", action="store_true")
    args = parser.parse_args()
    if min(args.minutes, args.seeds, args.workers) <= 0 or (args.requests is not None and args.requests <= 0):
        parser.error("workload, seeds and workers must be positive")
    with Pool(args.workers) as pool:
        for slow in (False, True):
            for jitter in (60, 120):
                runs = pool.map(simulate, [(seed, args.minutes, slow, jitter, args.trace, args.requests)
                                           for seed in range(args.seeds)])
                for seed, run in enumerate(runs):
                    print("run", int(slow), jitter, seed, *run, flush=True)
                print("slow", slow, "jitter", jitter, "OK/min 429s gap429s posts/min latency excess idle completed minutes",
                      *(round(mean(col), 4) for col in zip(*runs)), flush=True)
