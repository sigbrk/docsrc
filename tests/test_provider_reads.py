"""Exercise disposable provider reads with real children and no live network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from docsrc.acquisition import network, provider_read
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import LeaseLost, Scheduler
from docsrc.core.commands import Conflict, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.io_steps import IO
from docsrc.core.library import Library
from docsrc.server.runtime import WriterDispatch
from test_connectors import FEED

HOST = "example.org"
URL = f"https://{HOST}/feed"
# Stand in for DNS or a validated public socket inside the worker. Use the
# real HTTP parser, request/response protocol and process cleanup.
CHILD = """
import os, socket, sys, time
from pathlib import Path
from docsrc.acquisition import network, provider_read
def mark():
    if sys.argv[1]:
        Path(sys.argv[1], str(os.getpid())).touch()
def hang(*args, **kwargs):
    mark()
    time.sleep(20)
    raise AssertionError("DNS stub survived the test")
def connect(*args, **kwargs):
    global peer
    if sys.argv[3] == "timing" and not Path(sys.argv[1]).exists():
        time.sleep(.35)
    client, peer = socket.socketpair()
    if sys.argv[3] == "hold":
        root=Path(sys.argv[1])
        (root/"waiting").touch()
        end=time.monotonic()+8
        while not (root/"release").exists() and time.monotonic()<end:
            time.sleep(.01)
    peer.sendall(bytes.fromhex(sys.argv[2]))
    if sys.argv[3] == "hang":
        mark()
    else:
        peer.shutdown(socket.SHUT_WR)
    return client
if sys.argv[2]:
    network.connect_public = connect
else:
    socket.getaddrinfo = hang
if sys.argv[3] == "timing":
    import http.client
    original = http.client.HTTPConnection.request
    def record(*args, **kwargs):
        if not Path(sys.argv[1]).exists():
            time.sleep(.08)  # variable delay between starting and writing the request
        sent = time.monotonic()
        result = original(*args, **kwargs)
        with Path(sys.argv[1]).open("a") as output:
            print(sent, file=output)
        return result
    http.client.HTTPConnection.request = record
if sys.argv[3] == "wire":
    import http.client
    original = http.client.HTTPConnection.request
    def record(*args, **kwargs):
        result = original(*args, **kwargs)
        with Path(sys.argv[1]).open("ab") as output:
            output.write(peer.recv(65536))
        return result
    http.client.HTTPConnection.request = record
provider_read.main()
"""


def transport(response=b"", *, markers="", hang=False, wire=None):
    mode="wire" if wire is not None else "hang" if hang else ""
    return patch.object(provider_read, "_WORKER", [sys.executable, "-P", "-c", CHILD,
                                                  str(wire or markers), response.hex(), mode])


def drive(dispatch, done):
    stop = time.monotonic() + 5
    while not done():
        if time.monotonic() >= stop:
            raise AssertionError("writer did not make progress")
        if not dispatch.run_one():
            time.sleep(.005)


class ProviderReadTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.markers = self.root / "pids"
        self.markers.mkdir()

    def test_writer_wait_respects_next_job_deadline(self):
        dispatch=WriterDispatch()
        self.addCleanup(dispatch.close)
        with patch.object(time,"monotonic",return_value=10),patch.object(dispatch.ready,"wait") as wait:
            dispatch.tick(10.012)
            self.assertAlmostEqual(wait.call_args.args[0],.012)
            wait.reset_mock()
            dispatch.tick(10)
            wait.assert_not_called()
            job=dispatch.submit(lambda:42)
            dispatch.tick(10.04)
            self.assertEqual(job.result(),42)
            wait.assert_not_called()

    def test_removed_connector_reaps_active_provider_read(self):
        state=self.root/"state"
        initialize(state,self.root/"notes")
        definition=ScheduleDefinition(kind="rss",initial_mode="available",settings={"endpoint":URL})
        with open_installation(state) as (installation,db):
            scheduler=Scheduler(Library(installation,db))
            item=scheduler.configure(LOCAL_OWNER,definition)
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            dispatch=WriterDispatch(db)
            def recurring():
                return dispatch.submit(lambda:scheduler.run_due_steps(LOCAL_OWNER,mutate=dispatch.mutate),
                                       network=True,lane="recurring")
            try:
                with transport(markers=self.markers):
                    old=recurring()
                    drive(dispatch,lambda:len(list(self.markers.iterdir()))==1)
                    current=scheduler.list(LOCAL_OWNER)[0]
                    def remove():
                        removed=scheduler.remove_source(LOCAL_OWNER,current["id"],current["revision"],
                                                        current["generation"],URL)
                        dispatch.cancel_connector(current["generation"])
                        return removed
                    removed=dispatch.submit(remove)
                    drive(dispatch,removed.done)
                    self.assertTrue(removed.result()["deleted"])
                    self.assertEqual(scheduler.due(),[])
                    recreated=scheduler.configure(LOCAL_OWNER,definition)
                    self.assertNotEqual(recreated["generation"],item["generation"])
                    scheduler.control(LOCAL_OWNER,recreated["id"],recreated["revision"],enabled=True)
                    drive(dispatch,old.done)
                    self.assertIsInstance(old.exception(),LeaseLost)
                    self.assert_reaped(1)
                with transport(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"+FEED):
                    new=recurring()
                    drive(dispatch,new.done)
                result,=new.result()
                self.assertEqual(result["generation"],recreated["generation"])
                self.assertEqual(result["counts"]["staged"],2)
            finally:
                dispatch.close()

    def assert_reaped(self, count):
        children = list(self.markers.iterdir())
        self.assertEqual(len(children), count)
        for child in children:
            with self.assertRaises(ChildProcessError):
                os.waitpid(int(child.name), os.WNOHANG)

    def test_recurring_reaps_repeated_stalls_even_with_spare_occupied(self):
        state = self.root / "state"
        initialize(state, self.root / "notes")
        with open_installation(state) as (installation, db):
            scheduler = Scheduler(Library(installation, db))
            item = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(
                kind="rss", initial_mode="available", settings={"endpoint": URL}))
            scheduler.control(LOCAL_OWNER, item["id"], item["revision"], enabled=True)
            dispatch = WriterDispatch(db)
            release = Event()

            def adapter():
                yield IO(lambda: release.wait(20), deadline=time.monotonic() + 60)

            def poll():
                return dispatch.submit(lambda: scheduler.run_due_steps(LOCAL_OWNER, mutate=dispatch.mutate),
                                       network=True, lane="recurring")

            def expire():
                with patch("docsrc.server.runtime.time") as clock:
                    clock.monotonic.return_value = time.monotonic() + 601
                    dispatch.run_one()

            try:
                stalled = dispatch.submit(adapter, network=True, lane="poll")
                dispatch.run_one()
                expire()
                self.assertIsInstance(stalled.exception(timeout=0), TimeoutError)
                for attempt in range(1, 5):
                    response = b"HTTP/1.1 200 OK\r\nContent-Type: " if attempt % 2 == 0 else b""
                    with transport(response, markers=self.markers, hang=True):
                        failed = poll()
                        drive(dispatch, lambda: len(list(self.markers.iterdir())) == attempt)
                        write = dispatch.submit(lambda: db.execute("SELECT 1").fetchone()[0])
                        drive(dispatch, write.done)
                        self.assertEqual(write.result(), 1)
                        self.assertFalse(failed.done())
                        expire()
                        drive(dispatch, failed.done)
                    result, = failed.result()
                    self.assertEqual(result["error_code"], "network_timeout")
                    runs = scheduler.live_polls.view("reference", item["generation"])
                    self.assertEqual(len(runs), attempt)
                    self.assertEqual((runs[0]["origin"], runs[0]["outcome"], runs[0]["code"]),
                                     ("scheduled", "failed", "network_timeout"))
                    self.assertEqual(sum(b["failed"] for b in result["poll_activity"]["buckets"]), attempt)
                    row = scheduler._row(item["id"])
                    self.assertIsNone(row["cursor"])
                    self.assertIsNone(row["lease_until"])
                    self.assertEqual(row["failure_count"], attempt)
                    self.assert_reaped(attempt)
                    self.assertFalse(dispatch.draining.done())
                    # Advance to the scheduler's actual retry time.
                    scheduler.clock = lambda due=row["due_at"]: datetime.fromisoformat(due)

                with transport(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + FEED):
                    healthy = poll()
                    drive(dispatch, healthy.done)
                result, = healthy.result()
                self.assertIsNone(result["error_code"])
                self.assertEqual(result["counts"], {"replayed": 0, "staged": 2})
                runs = scheduler.live_polls.view("reference", item["generation"])
                self.assertEqual([run["outcome"] for run in runs], ["complete"] + ["failed"]*4)
                self.assertFalse(dispatch.draining.done())
            finally:
                release.set()
                dispatch.close()

    def test_shutdown_reaps_both_poll_lanes_including_untimed_media(self):
        dispatch = WriterDispatch()

        def step(deadline):
            yield IO(lambda: network.fetch(URL, 100, HOST), deadline=deadline)

        with transport(markers=self.markers):
            jobs = [dispatch.submit(lambda: step(None), network=True, lane="poll"),
                    dispatch.submit(lambda: step(time.monotonic() + 60), network=True, lane="recurring")]
            try:
                drive(dispatch, lambda: len(list(self.markers.iterdir())) == 2)
            finally:
                start = time.monotonic()
                dispatch.close()
            self.assertLess(time.monotonic() - start, 3)
            self.assertTrue(all(isinstance(job.exception(), Conflict) for job in jobs))
            self.assert_reaped(2)

    def test_inline_cli_poll_expires_without_a_writer_tick(self):
        state = self.root / "state"
        initialize(state, self.root / "notes")
        def fast_timeout(url, limit, host):
            return network.fetch(url, limit, host, timeout=.25, read_seconds=.25)

        with open_installation(state) as (installation, db), transport(markers=self.markers):
            scheduler = Scheduler(Library(installation, db), get=fast_timeout)
            item = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(
                kind="rss", initial_mode="available", settings={"endpoint": URL}))
            with patch("socket.getaddrinfo", side_effect=AssertionError("unisolated read")):
                failed = scheduler.poll(LOCAL_OWNER, item["id"])
            self.assertEqual(failed["error_code"], "network_timeout")
        self.assert_reaped(1)
        self.assertIsNone(network.isolated_read.get())

    def test_simultaneous_timeouts_cannot_be_swallowed_or_retried_in_place(self):
        dispatch = WriterDispatch()
        def enrichment():
            for _ in range(2):
                try:
                    network.fetch(URL, 100, HOST)
                except TimeoutError:
                    pass
            return "partial"

        def step():
            return (yield IO(enrichment, deadline=time.monotonic() + 60))

        with transport(markers=self.markers):
            try:
                jobs = [dispatch.submit(step, network=True, lane=lane) for lane in ("poll", "recurring")]
                drive(dispatch, lambda: len(list(self.markers.iterdir())) == 2)
                with patch("docsrc.server.runtime.time") as clock:
                    clock.monotonic.return_value = time.monotonic() + 61
                    dispatch.run_one()
                drive(dispatch, lambda: all(job.done() for job in jobs))
                self.assertTrue(all(isinstance(job.exception(), TimeoutError) for job in jobs))
                self.assert_reaped(2)
                self.assertIsNone(dispatch.draining)
                self.assertFalse(dispatch.active)
            finally:
                dispatch.close()

    def test_http_error_preserves_cooldown_and_redacted_diagnostics(self):
        response = (b'HTTP/1.1 429 Too Many Requests\r\nRetry-After: 700\r\nX-RateLimit-Reset: 1234\r\n'
                    b'Content-Type: application/json\r\nSet-Cookie: private\r\n\r\n{"message":"cookie-secret cursor-secret"}')
        with transport(response), self.assertRaises(HTTPError) as caught:
            provider_read.ProviderReads(None).run(lambda: network.fetch(
                URL + "?cursor=cursor-secret", 4096, HOST, http_errors=True, capture_error_json=True,
                cookie_header="id=cookie-secret"))
        error = caught.exception
        self.assertEqual(error.code, 429)
        self.assertEqual(error.headers["Retry-After"], "700")
        self.assertEqual(error.headers["X-RateLimit-Reset"], "1234")
        self.assertNotIn("Set-Cookie", error.headers)
        self.assertIn("[redacted] [redacted]", error.body_json)
        self.assertNotIn("secret", error.body_json)

    def twex_service(self):
        from docsrc.acquisition import twex
        trace = self.root / "transport"
        child = r"""
import http.client, os, socket, sys, time
from pathlib import Path
from docsrc.acquisition import network, provider_read
log = Path(sys.argv[1])
def event(tag):
    with log.open("a") as out:
        print(tag, os.getpid(), time.monotonic(), file=out)
def connect(host, **kwargs):
    global peer
    event("connect")
    client, peer = socket.socketpair()
    client.settimeout(kwargs["timeout"])
    return client
network.connect_public = connect
write = http.client.HTTPConnection.request
def respond(self, method, path, body, headers):
    write(self, method, path, body, headers)
    wire = peer.recv(65536)
    assert (b"Authorization: Bearer " in wire) == (self.host == "api.twexapi.io")
    event(path)
    if path == "/no-headers":
        return
    if path == "/stall":
        time.sleep(30)
    elif path == "/drop":
        peer.close()
    elif path == "/limit":
        peer.sendall(b"HTTP/1.1 429 Limited\r\nRetry-After: 5\r\nContent-Length: 0\r\n\r\n")
    else:
        close = b"Connection: close\r\n" if path == "/close" else b""
        peer.sendall(b"HTTP/1.1 200 OK\r\n"+close+b"Content-Length: 2\r\n\r\n{}")
        if path == "/stale":
            peer.close()
http.client.HTTPConnection.request = respond
provider_read.main()
"""
        self.enterContext(patch.object(provider_read, "_WORKER", [sys.executable, "-P", "-c", child, str(trace)]))
        dispatch = WriterDispatch()
        self.addCleanup(dispatch.close)
        def send(path, key="test-key", *, host=twex.HOST, lane="poll", timeout=8, work=None, deadline=None):
            def step():
                def fetch():
                    auth = dict(bearer=key, json_body={}) if host == twex.HOST else {}
                    return network.fetch("https://"+host+path, 4096, host, http_errors=True, timeout=timeout, **auth)
                return (yield IO(lambda: work(fetch) if work else fetch(), deadline=deadline))
            job = dispatch.submit(step, network=True, lane=lane)
            drive(dispatch, job.done)
            return job.result()
        return dispatch, send, trace

    def test_twex_headers_timeout_identifies_the_stage_without_replaying(self):
        dispatch, send, trace = self.twex_service()
        # The server accepts the POST but never sends response headers.
        with self.assertRaisesRegex(network.NetworkFailure, "timeout waiting for response headers"):
            send("/no-headers", timeout=.15)
        dispatch.close()
        self.assertEqual([line.split()[0] for line in trace.read_text().splitlines()], ["connect", "/no-headers"])

    def test_twex_reuses_only_healthy_connections_with_the_same_credential(self):
        dispatch, send, trace = self.twex_service()
        for path in ("/thread", "/search", "/close", "/stale", "/thread"):
            self.assertEqual(send(path, lane="backend:twexapi" if path == "/thread" else "poll"), b"{}")
        self.assertEqual(send("/rotated", "other-key"), b"{}")
        dispatch.close()
        events = [line.split() for line in trace.read_text().splitlines()]
        self.assertEqual([e[0] for e in events], [
            "connect", "/thread", "/search", "/close", "connect", "/stale", "connect", "/thread",
            "connect", "/rotated"])
        for pid in {int(e[1]) for e in events}:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_shared_pool_partitions_hosts_and_credentials(self):
        dispatch, send, trace = self.twex_service()
        send("/thread")
        for host in ("api.fxtwitter.com", "eutils.ncbi.nlm.nih.gov", "arctic-shift.photon-reddit.com", "www.youtube.com"):
            send("/feeds/videos.xml", host=host)
            send("/feeds/videos.xml", host=host)
        send("/again")
        send("/rotated", "other-key")
        dispatch.close()
        events = [line.split()[0] for line in trace.read_text().splitlines()]
        self.assertEqual(events.count("connect"), 6)
        self.assertEqual(events[-3:], ["/again", "connect", "/rotated"])

    def test_twex_reused_connection_obeys_deadline_and_idle_expiry(self):
        dispatch, send, trace = self.twex_service()
        self.assertEqual(send("/ok"), b"{}")
        with self.assertRaises(TimeoutError):
            send("/stall", deadline=time.monotonic() + .4)
        events = trace.read_text().splitlines()
        self.assertEqual([e.split()[0] for e in events], ["connect", "/ok", "/stall"])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(events[-1].split()[1]), 0)
        self.assertEqual(send("/new", timeout=.1), b"{}")
        pid = int(trace.read_text().splitlines()[-1].split()[1])
        def reaped():
            try:
                os.kill(pid, 0)
                return False
            except ProcessLookupError:
                return True
        drive(dispatch, reaped)

    def test_twex_shutdown_reaps_active_and_idle_workers(self):
        from docsrc.acquisition import twex
        dispatch, send, trace = self.twex_service()
        self.assertEqual(send("/warm"), b"{}")
        def step():
            return (yield IO(lambda: network.fetch(twex.BASE+"/stall", 4096, twex.HOST, bearer="test-key")))
        stalled = dispatch.submit(step, network=True, lane="poll")
        drive(dispatch, lambda: "/stall" in trace.read_text())
        self.assertEqual(send("/other", lane="backend:twexapi"), b"{}")
        dispatch.close()
        self.assertIsInstance(stalled.exception(), Conflict)
        pids = {int(line.split()[1]) for line in trace.read_text().splitlines()}
        self.assertEqual(len(pids), 2)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_twex_throttle_reports_actual_spacing_on_reused_socket(self):
        from docsrc.acquisition import backend_rates, pacing, twex
        from docsrc.connectors.http_diagnostics import http_failure
        _, send, trace = self.twex_service()
        backend_rates.save(self.root, "twexapi", {"requests_per_hour": 36000, "endpoints": {"search": 12000}})
        def attempt(fetch):
            with pacing.request(self.root, "twexapi", lambda: twex._rates(self.root), endpoint="search"):
                try:
                    return fetch()
                except HTTPError as error:
                    backend_rates.failed(error)
                    raise
        send("/first", work=attempt)
        with self.assertRaises(HTTPError) as caught:
            send("/limit", work=attempt)
        failure = http_failure(caught.exception, "twitter", "https://x.com/Fixture", "archive", "now")
        self.assertTrue(failure["connection_reused"])
        self.assertGreaterEqual(failure["write_gap_ms"], 300)
        self.assertEqual(failure["search_write_gap_ms"], failure["write_gap_ms"])
        first, second = [float(e.split()[2]) for e in trace.read_text().splitlines()[1:]]
        self.assertAlmostEqual(failure["write_gap_ms"], (second-first)*1000, delta=20)

    def test_twex_failed_reuse_never_replays_a_paid_request(self):
        dispatch, send, trace = self.twex_service()
        self.assertEqual(send("/first"), b"{}")
        with self.assertRaises(network.NetworkFailure):
            send("/drop")
        with self.assertRaises(HTTPError) as caught:
            send("/limit")
        self.assertEqual(caught.exception.code, 429)
        self.assertEqual(caught.exception.headers["Retry-After"], "5")
        self.assertEqual(send("/last"), b"{}")
        self.assertEqual([line.split()[0] for line in trace.read_text().splitlines()],
                         ["connect", "/first", "/drop", "connect", "/limit", "connect", "/last"])

    def test_twex_http_writes_remain_spaced_after_variable_connection_times(self):
        from docsrc.acquisition import backend_rates, pacing, twex
        # The first child takes longer to connect. Measuring only parent process
        # launches would put both the next thread and search too close together.
        times=self.root/"writes"
        response=b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{}"
        backend_rates.save(self.root,"twexapi",{"requests_per_hour":7200,"endpoints":{"search":2880}})
        with patch.object(provider_read,"_WORKER",[sys.executable,"-P","-c",CHILD,str(times),response.hex(),"timing"]):
            for url in (twex.SEARCH,twex.THREAD,twex.SEARCH):
                with pacing.request(self.root,"twexapi",lambda:twex._rates(self.root),endpoint=twex.endpoint_group(url)):
                    provider_read.ProviderReads(None).run(lambda:network.fetch(url,4096,twex.HOST))
        first,thread,second=map(float,times.read_text().splitlines())
        self.assertGreaterEqual(thread-first,.5)
        self.assertGreaterEqual(second-thread,.5)
        self.assertGreaterEqual(second-first,1.25)

    def test_twex_throttle_on_wire(self):
        from docsrc.acquisition import twex
        from docsrc.connectors.http_diagnostics import http_failure
        wire=self.root/"wire"
        response=(b'HTTP/1.1 429 Too Many Requests\r\nContent-Type: application/json\r\n'
                  b'Retry-After: 24\r\nConnection: close\r\n\r\n'
                  b'{"msg":"Rate limit exceeded. Retry after 2.35 seconds. privatecursor synthetic-key",'
                  b'"data":{"access_token":"secret"}}')
        with transport(response,wire=wire), patch.object(twex,"key",return_value="synthetic-key"):
            with self.assertRaises(HTTPError) as raised:
                provider_read.ProviderReads(None).run(lambda:twex.fetch(self.root,twex.PAGE,4096,twex.HOST,
                    payload={"screen_name":"Fixture","next_cursor":"privatecursor"}))
        self.assertIn(b"Authorization: Bearer synthetic-key\r\n",wire.read_bytes())
        failure=http_failure(raised.exception,"twitter","https://x.com/Fixture","archive","now")
        self.assertEqual(failure["retry_after_seconds"],24)
        self.assertIn("Rate limit exceeded",failure["body_text"])
        for secret in ("synthetic-key","privatecursor","secret"):
            self.assertNotIn(secret,str(failure))

    def test_twex_embedded_throttle_respects_the_longer_http_header(self):
        from docsrc.acquisition import twex
        from docsrc.connectors import rate_limits
        response=(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                  b"Retry-After: 74\r\nConnection: close\r\n\r\n"
                  b'{"code":429,"retry_after":2.3,"msg":"Slow down"}')
        with transport(response),patch.object(twex,"key",return_value="synthetic-key"):
            with self.assertRaises(HTTPError) as raised:
                provider_read.ProviderReads(None).run(lambda:twex.fetch(self.root,twex.PAGE,4096,twex.HOST,
                    payload={"screen_name":"Fixture"}))
        self.assertEqual(raised.exception.retry_seconds,3)
        self.assertEqual(rate_limits.retry_delay("twexapi",raised.exception,datetime.now(timezone.utc),1),74)

    def test_fxtwitter_requests_on_wire_and_retry_after_failed_continuation(self):
        # Exercise the real HTTP writer and worker, replacing only the public socket.
        from docsrc.core.status import connector_http_failure
        from test_twitter_timeline import page, node
        now=datetime.now(timezone.utc)-timedelta(hours=2)
        published=now+timedelta(hours=1)
        state=self.root/"state"
        initialize(state,self.root/"notes")
        headers=b"\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n"
        ok=b"HTTP/1.1 200 OK"+headers
        error=b'{"code":500,"results":[],"cursor":{"top":null,"bottom":null}}'
        wire=self.root/"wire"
        token="opaque+/=:%&? "+("x"*2100)
        with open_installation(state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=lambda:now)
            # A backfill continuation belongs to the archive after the first page.
            # Open a live window with two eligible posts instead.
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="from_now",
                settings={"page_size":17,"accounts":[{"author_url":"https://x.com/MixedCase"}]}))
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            now+=timedelta(hours=2)
            def poll(response):
                nonlocal now
                with transport(response,wire=wire):
                    result,=scheduler.run_due(LOCAL_OWNER)
                now=max(datetime.fromisoformat(result[k]) for k in ("due_at","provider_next_at"))
                return result
            first=poll(ok+page(node(43,author="MixedCase",date=published+timedelta(minutes=1)),bottom=token))
            self.assertEqual(first["intake_totals"],{"staged":1})
            self.assertEqual(first["coverage"],"continuation")
            retry=b"HTTP/1.1 500 Error\r\nRetry-After: 900"+headers+error
            for n,response in enumerate((b"HTTP/1.1 500 Error"+headers+error,ok+error,retry),1):
                attempted=now
                failed=poll(response)
                self.assertEqual(failed["error_code"],"http_500")
                minimum,maximum=((30,36),(60,72),(900,900))[n-1]
                self.assertTrue(minimum<=(now-attempted).total_seconds()<=maximum)
                self.assertIsNone(failed["provider_backoff_until"])
                self.assertIsNone(failed["provider_pause_until"])
                self.assertIsNone(failed["last_completed_end"])
                self.assertEqual(failed["window_end"],first["window_end"])
                run=scheduler.live_polls.view("reference",item["generation"])[0]
                self.assertEqual(run["failure_count"],n)
                self.assertEqual(run["outcome"],"failed")
                record=connector_http_failure(scheduler.library,LOCAL_OWNER,"reference",run["response_id"])
                self.assertEqual((record["page_size"],record["with_replies"],record["continuation"]),(17,True,True))
                self.assertNotIn("opaque",str(record))
            scheduler=Scheduler(Library(i,db),clock=lambda:now)
            summary,=scheduler.overview(LOCAL_OWNER,"reference",start=None,end=0,step=1)
            self.assertEqual((summary["error_codes"],summary["failure_count"]),(["http_500"],3))
            final=poll(ok+page(node(42,author="MixedCase",date=published)))
            self.assertEqual(final["intake_totals"],{"staged":2})
            self.assertEqual(final["last_completed_end"],first["window_end"])
            self.assertEqual(final["failure_count"],0)
            self.assertEqual(sum(b["failed"] for b in final["poll_activity"]["buckets"]),3)
            self.assertEqual(sum(b["poll_errors"] for b in final["poll_activity"]["buckets"]),3)
        requests=wire.read_bytes().decode("ascii").strip().split("\r\n\r\n")
        self.assertEqual(len(requests),5)
        for index,request in enumerate(requests):
            line,*fields=request.split("\r\n")
            method,target,version=line.split()
            self.assertEqual((method,urlsplit(target).path,version),("GET","/2/profile/MixedCase/statuses","HTTP/1.1"))
            query={"count":["17"],"with_replies":["true"]}
            if index:
                query["cursor"]=[token]
            self.assertEqual(parse_qs(urlsplit(target).query,strict_parsing=True),query)
            self.assertIn("Host: api.fxtwitter.com",fields)
            self.assertIn("Accept: application/json",fields)
            self.assertIn("Accept-Encoding: identity",fields)
            self.assertNotIn("Cookie:",request)
        with self.assertRaises(ValueError):
            network.clean_url("https://api.fxtwitter.com"+target)
        with self.assertRaises(ValueError):
            network.clean_url("https://example.org"+target,provider_request=True)
        with self.assertRaises(ValueError):
            network.clean_url("https://api.fxtwitter.com"+target+"x"*2048,provider_request=True)

    def test_fxtwitter_archive_keeps_backfill_cursor_through_live_failure_and_restart(self):
        from test_twitter_timeline import node, page
        now=datetime.now(timezone.utc)
        published=now-timedelta(hours=1)
        state=self.root/"state"
        initialize(state,self.root/"notes")
        wire=self.root/"wire"
        headers=b"\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n"
        ok=b"HTTP/1.1 200 OK"+headers
        with open_installation(state) as (i,db):
            scheduler=Scheduler(Library(i,db),clock=lambda:now)
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/Fixture","include_thread":False,"media":"none"}]}))
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            with transport(ok+page(bottom="older+/=")):
                first,=scheduler.run_due(LOCAL_OWNER)
            self.assertEqual(first["coverage"],"continuation")
            now=max(datetime.fromisoformat(first[k]) for k in ("due_at","provider_next_at"))
            with transport(b"HTTP/1.1 500 Error"+headers+b"{}",wire=wire):
                failed,=scheduler.run_due(LOCAL_OWNER)
            self.assertEqual(failed["error_code"],"http_500")
            self.assertEqual(failed["window_begin"],first["window_end"])
            self.assertIsNone(failed["last_completed_end"])
            now=datetime.fromisoformat(failed["provider_next_at"])
        with open_installation(state) as (i,db), transport(ok+page(node(42,date=published)),wire=wire):
            scheduler=Scheduler(Library(i,db),clock=lambda:now)
            scheduler.run_due(LOCAL_OWNER)  # List the remaining archive page during live backoff.
            scheduler.run_due(LOCAL_OWNER)  # Stage its post.
            author=scheduler.list(LOCAL_OWNER)[0]["authors"][0]
            self.assertEqual(author["archive"]["counts"]["staged"],1)
            self.assertEqual(author["error_code"],"http_500")
        live,archive=[urlsplit(line.split()[1]) for line in wire.read_text().splitlines() if line.startswith("GET ")]
        self.assertEqual(live.path,archive.path)
        self.assertNotIn("cursor",parse_qs(live.query))
        self.assertEqual(parse_qs(archive.query)["cursor"],["older+/="])

    def test_fx_retry_hints_reach_live_and_archive_gates(self):
        from docsrc.connectors import rate_limits
        from docsrc.core.status import connector_http_failure
        now=datetime.now(timezone.utc)
        for index,(status,header,body,delay) in enumerate((
            (429,"Retry-After: 37",b'{"retry_after":5}',37),
            (429,"Retry-After: 3",b'{"message":"Retry after 22.2 seconds"}',23),
            (200,"Retry-After: 3",b'{"code":429,"retry_after":42}',42),
            (429,"X-RateLimit-Reset-At: "+(now+timedelta(seconds=89)).isoformat(),b'{}',89),
            (429,"X-RateLimit-Reset: "+str(int(now.timestamp())+65),b'{}',65),
        )):
            state=self.root/f"state{index}"
            initialize(state,self.root/f"notes{index}")
            response=(f"HTTP/1.1 {status} Fixture\r\nContent-Type: application/json\r\n"
                      f"{header}\r\nConnection: close\r\n\r\n").encode()+body
            with self.subTest(index=index),open_installation(state) as (i,db),transport(response):
                s=Scheduler(Library(i,db),clock=lambda:now)
                item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                    settings={"accounts":[{"author_url":"https://x.com/Fixture"}]}))
                failed=s.poll(LOCAL_OWNER,item["id"])
                self.assertEqual(failed["error_code"],"rate_limited")
                deadline=now+timedelta(seconds=delay)
                self.assertEqual(datetime.fromisoformat(failed["provider_pause_until"]),deadline)
                self.assertEqual(datetime.fromisoformat(rate_limits.live_gate(db,"twitter",now)),deadline)
                if header.startswith("Retry-After"):
                    record=connector_http_failure(s.library,LOCAL_OWNER,"reference",failed["last_poll_error"]["response_id"])
                    self.assertEqual(record["retry_after_seconds"],delay)

    def test_fxtwitter_rate_limit_bound_and_unsolicited_no_content_after_restart(self):
        now=datetime.now(timezone.utc)
        state=self.root/"state"
        initialize(state,self.root/"notes")
        with open_installation(state) as (i,db):
            s=Scheduler(Library(i,db),clock=lambda:now)
            item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                settings={"accounts":[{"author_url":"https://x.com/Fixture"}]}))
            s.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            with transport(b"HTTP/1.1 429 Limited\r\nRetry-After: 99999999999999999999\r\n\r\n"):
                failed,=s.run_due(LOCAL_OWNER)
            self.assertEqual(failed["error_code"],"rate_limited")
            deadline=now+timedelta(days=7)
        with open_installation(state) as (i,db):
            s=Scheduler(Library(i,db),clock=lambda:now)
            item,=s.list(LOCAL_OWNER)
            self.assertEqual(datetime.fromisoformat(item["provider_pause_until"]),deadline)
            now=deadline-timedelta(seconds=1)
            with transport(b"HTTP/1.1 204 No Content\r\n\r\n"):
                self.assertFalse(s.run_due(LOCAL_OWNER))
                now=deadline
                failed,=s.run_due(LOCAL_OWNER)
            # We do not send 'since', so 204 cannot establish coverage.
            self.assertEqual(failed["error_code"],"http_204")
            self.assertIsNone(failed["last_completed_end"])
            self.assertIsNone(failed["last_success"])

    def test_fxtwitter_errors_in_success_envelopes_obey_http_policy(self):
        from docsrc.core.status import connector_http_failure
        for code,expected,attempts in ((404,"http_404",2),(403,"credential_required",1),
                                       (429,"rate_limited",1),(400,"http_400",1)):
            with self.subTest(code=code):
                state=self.root/f"state-{code}"
                initialize(state,self.root/f"notes-{code}")
                wire=self.root/f"wire-{code}"
                response=(b"HTTP/1.1 200 OK\r\nConnection: close\r\nRetry-After: 720\r\n"
                          b"CF-Ray: 0123456789abcdef-IAD\r\nSet-Cookie: private=secret\r\n\r\n")+(
                    '{"code":%d,"message":"No access","results":[]}'%code).encode()
                with open_installation(state) as (i,db),transport(response,wire=wire),patch("docsrc.acquisition.tweet_timeline.time.sleep"):
                    now=datetime.now(timezone.utc)
                    s=Scheduler(Library(i,db),clock=lambda:now)
                    item=s.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",initial_mode="backfill",backfill_days=1,
                        settings={"accounts":[{"author_url":"https://x.com/Fixture","include_replies":False}]}))
                    failed=s.poll(LOCAL_OWNER,item["id"])
                    self.assertEqual(failed["error_code"],expected)
                    self.assertIsNone(failed["last_completed_end"])
                    self.assertEqual(sum(b["failed"] for b in failed["poll_activity"]["buckets"]),attempts)
                    self.assertEqual(sum(b["poll_errors"] for b in failed["poll_activity"]["buckets"]),1)
                    self.assertEqual(bool(failed["provider_pause_until"]),code==429)
                    if code==429:
                        self.assertEqual(datetime.fromisoformat(failed["provider_pause_until"])-now,timedelta(minutes=12))
                    if code==403:
                        self.assertEqual(datetime.fromisoformat(failed["due_at"])-now,timedelta(minutes=30))
                    record=connector_http_failure(s.library,LOCAL_OWNER,"reference",failed["last_poll_error"]["response_id"])
                    self.assertEqual((record["http_status"],record["api_status"]),(200,code))
                    self.assertEqual(record["cloudflare_ray"],"0123456789abcdef-IAD")
                    self.assertNotIn("secret",str(record))
                    self.assertFalse(record["with_replies"])
                    self.assertIn("No access",record["body_json"])
                self.assertEqual(wire.read_bytes().count(b"GET /2/profile/Fixture/statuses?count=20 HTTP/1.1"),attempts)

    def test_fxtwitter_plain_text_failure_is_redacted_and_linked_once(self):
        from docsrc.core.status import connector_http_failure, operations
        state=self.root/"state"
        initialize(state,self.root/"notes")
        response=(b"HTTP/1.1 500 Internal Server Error\r\nContent-Type: text/plain; charset=utf-8\r\n"
                  b"CF-Ray: 0123456789abcdef-IAD\r\nConnection: close\r\n\r\n"
                  b"Timeline failed upstream. Bearer private-token https://example.org/private?cursor=secret\n"
                  b"access_token=private-key\nCookie: session=secret; more=private")
        with open_installation(state) as (i,db), transport(response):
            lib=Library(i,db)
            scheduler=Scheduler(lib)
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
                settings={"accounts":[{"author_url":"https://x.com/Fixture"}]}))
            result=scheduler.poll(LOCAL_OWNER,item["id"])
            run,=scheduler.live_polls.view("reference",item["generation"])
            rid=run["steps"][-1]["response_id"]
            self.assertEqual(run["response_id"],rid)
            self.assertEqual(result["last_poll_error"]["response_id"],rid)
            record=connector_http_failure(lib,LOCAL_OWNER,"reference",rid)
            self.assertEqual(record["status"],500)
            self.assertEqual(record["cloudflare_ray"],"0123456789abcdef-IAD")
            self.assertIn("Timeline failed upstream",record["body_text"])
            self.assertEqual(operations(lib,LOCAL_OWNER)["operations"]["http_failures"],[record])
            self.assertNotIn("upstream",str(run))
            raw=db.execute("SELECT counts FROM connector_runtime").fetchone()[0]
            self.assertNotIn("secret",raw)
            self.assertNotIn("private",raw)

    def test_fxtwitter_404_retry_keeps_each_response_link(self):
        from docsrc.core.status import connector_http_failure, operations
        state=self.root/"state"
        initialize(state,self.root/"notes")
        response=(b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n"
                  b'{"code":404,"message":"Missing timeline instructions","cursor":"private-page"}')
        with open_installation(state) as (i,db), transport(response), patch("docsrc.acquisition.tweet_timeline.time.sleep"):
            lib=Library(i,db)
            scheduler=Scheduler(lib)
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
                settings={"accounts":[{"author_url":"https://x.com/Fixture"}]}))
            result=scheduler.poll(LOCAL_OWNER,item["id"])
            self.assertEqual(result["error_code"],"http_404")
            self.assertTrue(result["authors"][0]["privacy_unknown"])
            self.assertFalse(result["authors"][0]["protected"])
            run,=scheduler.live_polls.view("reference",item["generation"])
            timeline,=(step for step in run["steps"] if step["phase"]=="timeline")
            profile,=(step for step in run["steps"] if step["phase"]=="profile")
            self.assertEqual(timeline["number"],2)
            self.assertNotEqual(timeline["last_response_id"],timeline["response_id"])
            self.assertEqual(run["response_id"],timeline["response_id"])
            # Neither privacy probe should overwrite the failed timeline's response.
            links=[(timeline["last_response_id"],"/2/profile/{handle}/statuses"),
                   (timeline["response_id"],"/2/profile/{handle}/statuses"),
                   (profile["last_response_id"],"/2/profile/{handle}"),
                   (profile["response_id"],"/2/search/users")]
            failures=operations(lib,LOCAL_OWNER)["operations"]["http_failures"]
            self.assertCountEqual([f["id"] for f in failures],[rid for rid,_ in links])
            for rid,endpoint in links:
                record=connector_http_failure(lib,LOCAL_OWNER,"reference",rid)
                self.assertEqual((record["status"],record["endpoint"]),(404,endpoint))
                self.assertIn("Missing timeline instructions",record["body_json"])
                self.assertNotIn("private-page",record["body_json"])

    def test_body_bytes_type_redirect_and_response_limits(self):
        read = provider_read.ProviderReads(None).run
        with transport(b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 3\r\n\r\n\x00\n\xff"):
            self.assertEqual(read(lambda: network.fetch(URL, 3, HOST, content_type=("image/png",))),
                             ("image/png", b"\x00\n\xff"))
            with self.assertRaisesRegex(network.ProviderResponseError, "excessive"):
                read(lambda: network.fetch(URL, 2, HOST))
        with transport(b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\n\r\n"), self.assertRaises(network.Redirect) as caught:
            read(lambda: network.fetch(URL, 3, HOST, allow_redirects=True))
        self.assertEqual(caught.exception.location, "/elsewhere")
        # Exercise the real module entry point and public-origin check.
        with self.assertRaises(ValueError):
            read(lambda: network.fetch("https://127.0.0.1/", 1, "127.0.0.1"))
