"""Exercise disposable provider reads with real children and no live network."""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from docsrc.acquisition import network, provider_read
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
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
provider_read.main()
"""


def transport(response=b"", *, markers="", hang=False):
    return patch.object(provider_read, "_WORKER", [sys.executable, "-P", "-c", CHILD, str(markers),
                                                  response.hex(), "hang" if hang else ""])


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
            scheduler.poll(LOCAL_OWNER,item["id"])
            run,=scheduler.live_polls.view("reference",item["generation"])
            step=run["steps"][-1]
            self.assertEqual(step["number"],2)
            self.assertEqual(run["response_id"],step["response_id"])
            self.assertNotEqual(step["last_response_id"],step["response_id"])
            self.assertEqual(len(operations(lib,LOCAL_OWNER)["operations"]["http_failures"]),2)
            for rid in (step["last_response_id"],step["response_id"]):
                record=connector_http_failure(lib,LOCAL_OWNER,"reference",rid)
                self.assertEqual(record["status"],404)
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
