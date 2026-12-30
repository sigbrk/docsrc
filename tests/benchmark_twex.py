"""Offline provider pacing benchmark. Run with python tests/benchmark_twex.py.
Use --compare for all fixed API backends, --help for paired run settings.

Exercise the real writer, reservations and rate observer on a disposable
installation. Only time and the provider are simulated. No API key is used.
Comparison runs default to four paired seeds, one simulated hour each.
For independent validation after testing seeds 0–11, use --seed-offset 12.
For example, --compare mini-boundary --unavailable .01 --seeds 36 --seed-offset 12.
The gap column counts rejections due to arrivals being too close together
after excluding independently injected rejections.
Compare revisions with this same script and the desired src on PYTHONPATH.
Use --compare mini-headroom fx-headroom pubmed-headroom for room at the
configured pace. Compare matching cases starting at 1580 ms with no recent
measurements using --seeds 12 --unavailable .01 --compare mini-open fx-open
pubmed-open reddit-open youtube-open mini-tight fx-tight pubmed-tight
reddit-tight youtube-tight. The tight cases impose a 1520 ms service minimum.
With --jitter 60 --middle-jitter 120 the service sees doubled jitter for
the middle third of the run. Only the simulated service knows this schedule.
Compare mini-recover and mini-boundary for a 1300 ms service minimum.
The five -penalty cases start at 1705 ms with a rejection at 1700 ms and
the full 256-success wait. The service floor is 1300 ms. Append -tight
for 1520 ms, -edge for 1645 ms or -open for the unpressured backend floor.
Run both revisions with --seeds 64 --seed-offset 700 --minutes 60 --noise .04
--unavailable .01 --jitter 60 --compare mini-penalty fx-penalty pubmed-penalty
reddit-penalty youtube-penalty and repeat with --jitter 120. Divide the 429
counts by the number of seeds to compare mean rejections per hour.
To isolate larger recovery steps after a burst, use --minutes 5 --compare
mini-rebound fx-rebound pubmed-rebound reddit-rebound youtube-rebound.
For a provider-directed wait, add --retry-after 30 to --compare fx-lookup.
For 4% random 429s and 1% 503s, use --compare --noise .04 --unavailable .01.
To reproduce a stalled confirmation, use --compare mini-recover --noise 0 --every-503 25.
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


def after_burst(case: TwexTest, provider: str, instance: str, learned_ms: int) -> None:
    """Replay a known pace and two brief throttle bursts before timing recovery."""
    config = rate_limits.configuration(case.db, provider)
    step_ms = rate_limits.policy(provider).spacing_step_ms
    steps = round((learned_ms - config["interval_seconds"] * 1000) / step_ms)
    with case.db:
        state = rate_limits._state(case.db, provider)
        state["spacing"] = dict(hourly=config["requests_per_hour"], rejected=steps-1,
                                working=[steps+700//step_ms, steps+140//step_ms, steps])
        rate_limits._record(case.db, provider, instance, state)
    # At 1.3 s this fits inside the health window, including both cooldowns.
    # The timed run starts with the same 1.44 s fallback on both revisions.
    now = NOW - timedelta(seconds=90)
    for limited in [False]*44 + [True]*2 + [False]*4 + [True]*2:
        rate = rate_limits.limits(case.db, provider, now)
        gap = rate["interval_seconds"]
        previous = now
        now = max(datetime.fromisoformat(rate["next_at"]), previous + timedelta(seconds=gap))
        actual_ms = round((now - previous).total_seconds() * 1000)
        sample = pacing.Sample(gap, {"write_gap_ms": actual_ms}, rate["throttle_epoch"])
        error = HTTPError("https://" + backend_rates.API_HOSTS[provider], 429, "QPS", {}, None) if limited else None
        rate_limits.observe(case.db, provider, now, instance, error, sample=sample)
    rate = rate_limits.limits(case.db, provider, NOW)
    assert datetime.fromisoformat(rate["next_at"]) <= NOW and round(1000*rate["interval_seconds"]) == learned_ms+140


def learned_spacing(rule, hourly: int, learned_ms: int, penalty: bool) -> dict:
    step = rule.spacing_step_ms
    floor_ms = round(rule.minimum(hourly) * 1000)
    steps = (learned_ms - floor_ms) // step
    spacing = dict(hourly=hourly, rejected=steps-1,
                   working=[(2000-floor_ms)//step, steps+28, *range(steps+6, steps-1, -1)])
    if penalty:
        # Normal confirmation speed, maximum repeat delay and missed-slot debt.
        spacing.update(probe_delay=rule.max_probe_windows,
                       retry_samples=rule.probe_successes * rule.max_probe_windows)
    return spacing


def loaded(chance: float, *, faster=False, minutes=120, seed=0, jitter_ms=0, penalty=False,
           middle_jitter_ms=None, provider="twexapi", learned_ms=1300, minimum_ms=1300, latencies=LATENCIES_MS,
           report=True, retry_after=0, unavailable=0., every_503=0, slowdown=False, rebound=False):
    """Simulate overlapping reads, including responses arriving out of order.

    Start at a learned interval or at the configured rate. Reject faster arrivals and inject
    independent 429s. In the faster case the lower bound falls by 20 ms
    after 20 minutes. Only the request path is measured, without Save costs.
    """
    case = TwexTest()
    case.setUp()
    try:
        instance = case.configure(enabled=False)["id"]
        if provider == "twexapi":
            archive.set_quota(case.db, provider, NOW, None, 50, plan="mini")
        if rebound:
            after_burst(case, provider, instance, learned_ms)
        elif learned_ms:
            config = rate_limits.configuration(case.db, provider)
            with case.db:
                state = rate_limits._state(case.db, provider)
                state["spacing"] = learned_spacing(rate_limits.policy(provider), config["requests_per_hour"],
                                                   learned_ms, penalty)
                rate_limits._record(case.db, provider, instance, state)
        def clock():
            return (case.now - NOW).total_seconds()

        case.enterContext(patch.object(backend_rates, "perf_counter", clock))
        latency, noise = Random(715 + seed), Random(104 + seed)
        network = Random(123 + seed)
        compressed = errors_503 = 0
        confirmed = None
        stop = NOW + timedelta(minutes=minutes)
        sent = accepted = None
        active = []
        good = limited = recent = count = 0
        resume = case.now
        while True:
            rate = rate_limits.limits(case.db, provider, case.now)
            start = datetime.fromisoformat(rate["next_at"])
            if active and (len(active) >= rate["concurrency"] or active[0][0] <= start or start >= stop):
                case.now, _, context, slot, sample, error = heappop(active)
                if error:
                    context.run(backend_rates.failed, error)
                context.run(slot.__exit__, None, None, None)
                rate_limits.observe(case.db, provider, case.now, instance, error, sample=sample)
                if error and error.code == 429:
                    resume = max(resume, case.now + timedelta(seconds=min(7 * 86400, retry_after)))
                continue
            if start < resume:
                raise AssertionError("dispatched before the provider's Retry-After expired")
            if start >= stop:
                break
            case.now = start
            if provider == "twexapi":
                if not archive.reserve(case.db, provider, start, instance):
                    raise AssertionError("unexpected archive deferral")
            else:
                archive.live_attempt(case.db, provider, start, instance, track_window=False, lookup=True)
            context = Context()
            slot = pacing.request(case.state, provider, rate)
            sample = context.run(slot.__enter__)
            context.run(backend_rates.dispatched)
            if sent:
                context.run(backend_rates.measured_write, {"write_gap_ms": round((start - sent).total_seconds()*1000)})
            sent = start
            minimum = minimum_ms - 20 if faster and clock() >= 1200 else minimum_ms
            if slowdown and 1200 <= clock() < 1800:
                minimum += 200
            working = (rate.get("spacing") or {}).get("working_seconds")
            if confirmed is None and working is not None and round(working * 1000) < learned_ms:
                confirmed = clock() / 60
            error = None
            # Vary one-way delay within the observed round trip. A later
            # write can arrive too close to a previously delayed request.
            jitter = jitter_ms
            if middle_jitter_ms is not None and minutes * 60 / 3 <= clock() < 2 * minutes * 60 / 3:
                jitter = middle_jitter_ms
            arrival = start + timedelta(milliseconds=network.uniform(0, jitter))
            draw = noise.random()
            random_reject = draw < chance
            if random_reject or (accepted and arrival - accepted < timedelta(milliseconds=minimum)):
                compressed += not random_reject
                headers = {"Retry-After": str(retry_after)} if retry_after else {}
                error = HTTPError("https://" + backend_rates.API_HOSTS[provider], 429, "QPS", headers, None)
                limited += 1
            elif draw < chance + unavailable or (every_503 and (count+1) % every_503 == 0):
                # An admitted request may still fail upstream.
                accepted = arrival
                error = HTTPError("https://" + backend_rates.API_HOSTS[provider], 503, "unavailable", {}, None)
                errors_503 += 1
            else:
                accepted = arrival
                good += 1
                recent += stop - start <= timedelta(minutes=10)
            count += 1
            end = start + timedelta(milliseconds=latency.choice(latencies))
            heappush(active, (end, count, context, slot, sample, error))
        if not report:
            return good, limited, compressed, errors_503, confirmed, round(rate['interval_seconds']*1000)
        print(f"{chance:5.1%} {str(faster):6} {jitter_ms:6} {seed:4} {good:5} {limited:4} {compressed:4} {good/minutes:6.2f} "
              f"{recent/10:6.2f} {rate['interval_seconds']*1000:8.2f}", flush=True)
        return good / minutes
    finally:
        case.doCleanups()


# Representative sensitivity tests, not provider guarantees. The Fx latency
# mix includes the 5.3 s delays seen on slow profile requests. The remaining
# feed/API timings are synthetic. All cases use saturated queues.
FX_LATENCIES_MS = (590, 800, 970, 1100, 1300, 1550, 1920, 2600, 3800, 5300)
PUBMED_LATENCIES_MS = (280, 310, 450, 670, 820, 1150)
CASES = {
    "mini-headroom": ("twexapi", 0, 850, LATENCIES_MS),
    "mini-recover": ("twexapi", 1580, 1300, LATENCIES_MS),
    "mini-boundary": ("twexapi", 1360, 1300, LATENCIES_MS),
    "mini-slowdown": ("twexapi", 1360, 1300, LATENCIES_MS),
    "mini-steady": ("twexapi", 1300, 1300, LATENCIES_MS),
    "fx-lookup": ("twitter", 0, 500, FX_LATENCIES_MS),
    "fx-headroom": ("twitter", 0, 0, FX_LATENCIES_MS),
    "pubmed": ("pubmed", 0, 350, PUBMED_LATENCIES_MS),
    "pubmed-headroom": ("pubmed", 0, 250, PUBMED_LATENCIES_MS),
    "reddit": ("reddit", 0, 0, (390, 640, 910, 1190, 1450, 2600)),
    "youtube": ("youtube", 0, 0, (380, 580, 810, 1190, 1600, 2350)),
}
# Isolate a fallback from a proven 1.3 s interval. A 1.24 s service floor
# tolerates the default 60 ms jitter. Reuse each backend's latency mix.
for _case in ("mini-headroom", "fx-headroom", "pubmed-headroom", "reddit", "youtube"):
    _provider, _, _floor, _delays = CASES[_case]
    _prefix = _case.split("-")[0]
    CASES[_prefix+"-rebound"] = (_provider, 1300, 1240, _delays)
    # Same learned spacing and no recent measurements. The scheduler
    # cannot see whether the provider has room or sits one jitter span away.
    CASES[_prefix+"-open"] = (_provider, 1580, _floor, _delays)
    CASES[_prefix+"-tight"] = (_provider, 1580, 1520, _delays)
    for suffix, minimum in (("", 1300), ("-tight", 1520), ("-edge", 1645), ("-open", _floor)):
        CASES[_prefix+"-penalty"+suffix] = (_provider, 1705, minimum, _delays)


def compare(name: str, chance: float, minutes: int, seeds: int, jitter_ms: int, retry_after: int,
            unavailable: float, every_503: int, seed_offset: int = 0, middle_jitter_ms: int | None = None):
    provider, learned, floor, delays = CASES[name]
    results = [loaded(chance, provider=provider, learned_ms=learned, minimum_ms=floor,
                      latencies=delays, seed=i, minutes=minutes, jitter_ms=jitter_ms, report=False,
                      retry_after=retry_after, unavailable=unavailable, every_503=every_503,
                      middle_jitter_ms=middle_jitter_ms, penalty="-penalty" in name,
                      slowdown=name=="mini-slowdown", rebound=name.endswith("-rebound"))
               for i in range(seed_offset, seed_offset + seeds)]
    good, limited, gap, failures, confirmed, final = zip(*results)
    times = [t for t in confirmed if t is not None]
    gain = f" first gain {sum(times)/len(times):.2f} min ({len(times)}/{seeds})" if times else ""
    pattern = f"1/{every_503}" if every_503 else f"{unavailable:.1%}"
    hint = f" Retry-After {retry_after}s" if retry_after else ""
    jitter = f"{jitter_ms:3}" if middle_jitter_ms is None else f"{jitter_ms}/{middle_jitter_ms}/{jitter_ms}"
    print(f"{name:14} {chance:5.1%} 429 + {pattern} 503 {jitter} ms{hint} {sum(good)/(seeds*minutes):6.2f} OK/min "
          f"{sum(limited):4} 429s {sum(gap):4} from spacing {sum(failures):4} 503s{gain}   final ms {final}", flush=True)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", nargs="*", choices=CASES)
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--seeds", type=int, default=4)
    parser.add_argument("--seed-offset", type=int, default=0, help="First seed in each comparison case")
    parser.add_argument("--noise", type=float, nargs="+", default=[.04])
    errors = parser.add_mutually_exclusive_group()
    errors.add_argument("--unavailable", type=float, default=0, help="Fraction of requests with independent 503s")
    errors.add_argument("--every-503", type=int, default=0, help="Return a 503 every N requests")
    parser.add_argument("--jitter", type=int, default=60)
    parser.add_argument("--middle-jitter", type=int,
                        help="Change one-way jitter (ms) for the middle third of each comparison run")
    parser.add_argument("--retry-after", type=int, default=0, help="Seconds requested on every comparison 429 (0 omits header)")
    args = parser.parse_args()
    if (args.minutes <= 0 or args.seeds <= 0 or args.seed_offset < 0 or args.jitter < 0 or args.retry_after < 0
            or (args.middle_jitter is not None and args.middle_jitter < 0)
            or args.every_503 < 0 or not (0 <= args.unavailable <= 1)
            or not all(0 <= n <= 1 - args.unavailable for n in args.noise)):
        parser.error("Use positive minutes and seeds, nonnegative seed offset and delays, and noise probabilities from 0 to 1.")
    if args.compare is not None:
        for name in args.compare or CASES:
            for chance in args.noise:
                compare(name, chance, args.minutes, args.seeds, args.jitter, args.retry_after,
                        args.unavailable, args.every_503, args.seed_offset, args.middle_jitter)
        raise SystemExit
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
