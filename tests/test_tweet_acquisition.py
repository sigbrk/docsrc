"""Original tweet algorithms through the unified registry; entirely offline fixtures."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from docsrc.acquisition import tweet_identity
from docsrc.acquisition.tweet_fetch import live_http
from docsrc.acquisition.network import Redirect, NetworkFailure
from docsrc.core.commands import IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, sha256


class TitleTest(unittest.TestCase):
    def test_sentence_then_clause_then_word(self):
        from docsrc.core.storage_layout import tweet_title
        sentence = "Petrol chemical refineries spread by product into the human biome via dilution is the solution"
        for tail in (". Dish", ". Dish detergent is one example."):
            self.assertEqual(tweet_title(sentence+tail,"x",limit=100),sentence)
        for separator in (", ", ": ", "; ", " - ", " — ", "–"):
            self.assertEqual(tweet_title("Growth accelerated"+separator+"despite the new headwinds","x",limit=30),
                             "Growth accelerated")
        self.assertEqual(tweet_title("First point. Next point. More, still more to come","x",limit=35),
                         "First point. Next point")
        self.assertEqual(tweet_title("A short sentence. Second one","x",limit=100),"A short sentence. Second one")
        self.assertEqual(tweet_title("The U.S. rate is 3.5% year-on-year today and rising","x",limit=38),
                         "The U.S. rate is 3.5% year-on-year")
        self.assertEqual(tweet_title("Look at example.org at 10:30 for more information","x",limit=31),
                         "Look at example.org at 1030 for")

    def test_plain_text_word_boundary_and_safe_names(self):
        from docsrc.core.storage_layout import tweet_title
        self.assertEqual(tweet_title("**Hello**\n_world_\t[More](https://example.org) next","x",limit=17),"Hello world More")
        self.assertEqual(tweet_title('A / B \\ C * ? < > : " | # D',"x",limit=100),"A B C D")
        self.assertEqual(tweet_title("CON first","x",limit=3),"_CO")
        self.assertEqual(tweet_title("日本語テスト","x",limit=3),"日本語")
        self.assertEqual(tweet_title("", "@writer",limit=100),"Tweet by @writer")


class TweetAcquisitionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state = root / "state"
        self.notes = root / "notes"
        initialize(self.state, self.notes)

    def test_thread_entry_without_quote_preserves_focal_quote(self):
        from docsrc.acquisition.tweet_fetch import LiveTweetFetcher
        entry = {"id":"42","text":"Focal post"}
        focal = {**entry,"quote":{"id":"33","text":"Quoted post"}}
        nodes = LiveTweetFetcher.thread_nodes({"thread":[entry]},focal,"42")
        self.assertEqual(nodes,[focal])

    def test_partial_provider_thread_follows_missing_ancestors(self):
        def post(i, author, parent=None):
            node = dict(id=str(i), url=f"https://x.com/{author}/status/{i}", text=f"Post {i}",
                        lang="en", author=dict(screen_name=author))
            if parent:
                node["replying_to_status"] = str(parent)
            return node

        focal = post(42, "fixture", 41)
        responses = {
            "/2/thread/42": dict(status=focal, thread=[post(41,"third",40), focal]),
            "/i/status/40/en": dict(tweet=post(40,"second",39)),
            "/i/status/39/en": dict(tweet=post(39,"first")),
        }
        def transport(endpoint, **kwargs):
            return json.dumps(dict(code=200, **responses[endpoint.removeprefix("https://api.fxtwitter.com")])).encode()

        with open_installation(self.state) as (installation, db):
            lib = Library(installation, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport) as fetch:
                saved = acquire(lib, LOCAL_OWNER, IntakeRequest("reply", "reference", AdmissionPolicy.AUTO_SAVE,
                    AcquisitionRequest(focal["url"])))
            body = lib.read_markdown(LOCAL_OWNER,saved.document_id).decode()
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["metadata"]["title"],"Post 42")
            self.assertRegex(body, r"(?s)Post 39.*Post 40.*Post 41.*Post 42")
            self.assertEqual(fetch.call_count, 3)
            assets = {a["name"]:a for a in lib._artifacts(saved.version_id)}
            record = json.loads(lib._path(assets["observation.json"]["path"]).read_bytes())
            self.assertEqual([(p["id"],p["reply_to"]) for p in record["thread"]["posts"]],
                             [("39",None),("40","39"),("41","40"),("42","41")])

    def test_native_status_and_media_dedup_exact_bytes_and_refresh(self) -> None:
        url = "https://x.com/fixture/status/42"
        photo = "https://pbs.twimg.com/media/photo.jpg"
        image = b"\xff\xd8\xffsynthetic JPEG"
        node = {"id": "42", "url": url, "text": "Focal text", "lang": "en",
                "author": {"screen_name": "fixture", "name": "Fixture Writer"},
                "media": {"photos": [{"url": photo}, {"url": photo}]},
                "quote": {"text": "Quoted text", "media": {"photos": [{"url": photo}]}}}
        before = {"id": "41", "url": "https://x.com/fixture/status/41", "text": "Earlier context", "lang": "en"}
        response = json.dumps({"code": 200, "status": node, "thread": [before, node, node]}, indent=2).encode()
        calls = Counter()

        def transport(endpoint, *, media=False, **kwargs):
            calls[endpoint] += 1
            if media:
                self.assertEqual(endpoint, photo + "?name=medium")
                return image
            self.assertEqual(endpoint, "https://api.fxtwitter.com/2/thread/42")
            return response

        def command(id, locator, refresh=False):
            return IntakeRequest(id, "reference", AdmissionPolicy.AUTO_SAVE,
                                 AcquisitionRequest(locator, reprocess=refresh))

        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                first = acquire(lib, LOCAL_OWNER, command("first", url))
                alias = acquire(lib, LOCAL_OWNER, command("alias", url.replace("x.com", "twitter.com") + "?s=20"))
                replay = acquire(lib, LOCAL_OWNER, command("first", url))
                self.assertEqual(first.document_id, alias.document_id)
                self.assertEqual(first.version_id, alias.version_id)
                self.assertEqual(first, replay)
                self.assertEqual(alias.status, "duplicate")
                self.assertEqual(sum(calls.values()), 2)
                self.assertEqual(calls[photo + "?name=medium"], 1)
                self.assertEqual(len(lib.list(LOCAL_OWNER)), 1)
                record = lib.list(LOCAL_OWNER)[0]
                self.assertEqual((record["namespace"], record["external_id"]), ("tweet_status", "42"))
                self.assertEqual(first.markdown_path, "reference/tweets/posts/@fixture — Focal text.md")
                paths = {a["role"]: a["path"] for a in lib._artifacts(first.version_id)}
                self.assertTrue(paths["provider_response"].startswith("reference/tweets/raw/"))
                self.assertTrue(paths["media"].startswith("reference/tweets/assets/"))
                self.assertFalse((self.notes / ".docsrc/assets").exists())
                self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.document_id, first.version_id,
                                                   "provider_response", "response-000.json"), response)
                name = sha256(image) + ".jpg"
                self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.document_id, first.version_id, "media", name), image)
                note = lib.read_markdown(LOCAL_OWNER, first.document_id).decode()
                self.assertIn('title: "Focal text"', note.split("\n---\n\n", 1)[0])
                self.assertEqual(note.split("\n---\n\n",1)[1].count("Focal text"), 1)
                self.assertIn("Earlier context", note)
                self.assertIn("Quoted text", note)
                self.assertNotIn("docsrc-asset:", note)
                self.assertIn("../assets/" + sha256(image), note)
                refreshed = acquire(lib, LOCAL_OWNER, command("refresh", url, True))
                self.assertEqual(refreshed.version_id, first.version_id)
                self.assertEqual(refreshed.status, "duplicate")
                self.assertEqual(sum(calls.values()), 4)

    def test_old_live_focal_quotation_is_repaired_without_touching_nested_quote(self):
        from docsrc.acquisition.tweet_fetch import LiveTweetFetcher
        from docsrc.acquisition.screenshot import quote_lines
        from docsrc.core.author_views import refresh
        node={"id":"42","url":"https://x.com/fixture/status/42","text":"Own focal post",
              "lang":"en","author":{"screen_name":"fixture","name":"Fixture"},
              "quote":{"id":"41","text":"Quoted text","lang":"en","author":{"screen_name":"other"}}}
        raw=json.dumps({"code":200,"status":node,"thread":[node]}).encode()

        def old_render(fetcher,nodes,*args,**kwargs):
            return ["\n".join(quote_lines(fetcher.render(n))) for n in nodes]

        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.tweet.live_http",return_value=raw),patch.object(
                    LiveTweetFetcher,"render_thread",old_render):
                receipt=acquire(lib,LOCAL_OWNER,IntakeRequest("quoted-style","reference",AdmissionPolicy.AUTO_SAVE,
                    AcquisitionRequest("https://x.com/fixture/status/42")))
            accepted=lib.read_markdown(LOCAL_OWNER,receipt.document_id)
            self.assertIn(b"> Own focal post",accepted)
            with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no refetch")):
                result=refresh(lib,"reference",enable=True,refresh_notes=True)
            self.assertEqual(result["tweet_notes_updated"],1)
            self.assertEqual(result["tweet_notes_unmatched"],0)
            visible=(self.notes/receipt.markdown_path).read_bytes()
            self.assertIn(b"\nOwn focal post\n",visible)
            self.assertIn(b"> Quoted text",visible)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,receipt.document_id),accepted)

    def test_unmatched_tweet_is_reported_without_rewriting_accepted_note(self):
        from docsrc.acquisition.tweet_fetch import LiveTweetFetcher
        from docsrc.core.author_views import refresh
        node={"id":"42","url":"https://x.com/fixture/status/42","text":"Evidence text",
              "lang":"en","author":{"screen_name":"fixture","name":"Fixture"}}
        raw=json.dumps({"code":200,"status":node,"thread":[node]}).encode()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.tweet.live_http",return_value=raw),patch.object(
                    LiveTweetFetcher,"render_thread",return_value=["> Unmatched historical text"]):
                receipt=acquire(lib,LOCAL_OWNER,IntakeRequest("unmatched-style","reference",AdmissionPolicy.AUTO_SAVE,
                    AcquisitionRequest("https://x.com/fixture/status/42")))
            accepted=lib.read_markdown(LOCAL_OWNER,receipt.document_id)
            with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no refetch")):
                result=refresh(lib,"reference",enable=True,refresh_notes=True)
            self.assertEqual(result["tweet_notes_checked"],1)
            self.assertEqual(result["tweet_notes_updated"],0)
            self.assertEqual(result["tweet_notes_unmatched"],1)
            self.assertEqual(result["tweet_notes_unmatched_items"][0]["document_id"],receipt.document_id)
            self.assertEqual((self.notes/receipt.markdown_path).read_bytes(),accepted)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_note_projections").fetchone()[0],0)

    def test_old_native_thread_can_be_rerendered_from_retained_responses(self):
        from docsrc.acquisition.tweet_fetch import LiveTweetFetcher
        from docsrc.core.tweet_presentation import render_note
        def node(sid,handle,text):
            return {"id":str(sid),"url":f"https://x.com/{handle}/status/{sid}","text":text,"lang":"en",
                    "author":{"screen_name":handle,"name":handle}}
        thread=[node(40,"fixture","Own first post"),node(41,"other","Other reply"),
                node(42,"fixture","Own final post")]
        raw=json.dumps({"code":200,"status":thread[-1],"thread":thread}).encode()
        def old_render(fetcher,nodes,*args,**kwargs):
            return [fetcher.render(n) for n in nodes]
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.tweet.live_http",return_value=raw),patch.object(
                    LiveTweetFetcher,"render_thread",old_render):
                receipt=acquire(lib,LOCAL_OWNER,IntakeRequest("legacy-style","reference",AdmissionPolicy.AUTO_SAVE,
                    AcquisitionRequest("https://x.com/fixture/status/42")))
            accepted=lib.read_markdown(LOCAL_OWNER,receipt.document_id)
            with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no refetch")):
                rendered=render_note(lib,receipt.version_id,accepted)
            self.assertIn(b"\nOwn first post\n",rendered)
            self.assertIn(b"\n> Other reply\n",rendered)
            self.assertIn(b"\nOwn final post\n",rendered)
            content=rendered.split(b"\n---\n\n",1)[1]
            self.assertLess(content.index(b"Own first post"),content.index(b"Other reply"))
            self.assertLess(content.index(b"Other reply"),content.index(b"Own final post"))
            from docsrc.core.author_views import refresh
            from docsrc.core.semantic_registry import SemanticRegistry
            with patch("docsrc.acquisition.tweet.live_http",side_effect=AssertionError("no refetch")):
                result=refresh(lib,"reference",enable=True,refresh_notes=True)
            self.assertEqual(result["tweet_notes_checked"],1)
            self.assertEqual(result["tweet_notes_updated"],1)
            self.assertEqual(result["tweet_notes_unmatched"],0)
            self.assertEqual((self.notes/receipt.markdown_path).read_bytes(),rendered)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,receipt.document_id),accepted)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],0)
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["pending_publication"],0)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,receipt.document_id),accepted)

    def test_conservative_original_matcher(self) -> None:
        candidate = {"status_id": None, "author_key": "fixture",
                     "timestamp_date": "2024-03-02", "timestamp_minute": "2024-03-02T12:30",
                     "text": "A sufficiently substantial identical tweet text for comparison"}
        known = dict(candidate, status_id="42")
        other = dict(candidate, status_id="43")
        self.assertEqual(tweet_identity.unique_tweet_match(candidate, [known]), (known, 1.0))
        self.assertEqual(tweet_identity.unique_tweet_match(candidate, [known, other]), (None, 0.0))
        self.assertEqual(tweet_identity.tweet_match_score(known, other), 0.0)
        self.assertIsNone(tweet_identity.validated_screenshot_timestamp("2024-03-02", "Mar 2"))
        self.assertEqual(tweet_identity.live_status_id("https://twitter.com/fixture/status/42"), "42")

    def test_redirect_and_rate_limit_transport(self) -> None:
        endpoint = "https://api.fxtwitter.com/2/thread/42"
        with patch("docsrc.acquisition.tweet_fetch.fetch", side_effect=Redirect("https://127.0.0.1/private")) as get:
            with self.assertRaises(ValueError):
                live_http(endpoint)
            get.assert_called_once()
        failure = HTTPError(endpoint, 429, "rate limited", None, None)
        with patch("docsrc.acquisition.tweet_fetch.fetch", side_effect=failure) as get:
            with self.assertRaises(HTTPError):
                live_http(endpoint)
            get.assert_called_once()

    def test_partial_fallback_and_no_rate_limit_fallback(self) -> None:
        url = "https://x.com/fixture/status/42"
        def command(id):
            return IntakeRequest(id, "reference", AdmissionPolicy.AUTO_SAVE, AcquisitionRequest(url))
        fallback = json.dumps({"url": url, "author_name": "Fixture",
                               "author_url": "https://x.com/fixture",
                               "html": '<blockquote class="twitter-tweet"><p>Fallback content</p></blockquote>'}).encode()
        def transport(endpoint, **kwargs):
            if endpoint.startswith("https://publish.twitter.com/"):
                return fallback
            return b'{"code":404}'
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=HTTPError(url, 429, "limit", None, None)) as get:
                with self.assertRaises(ValueError):
                    acquire(lib, LOCAL_OWNER, command("limited"))
                get.assert_called_once()
                self.assertEqual(lib.list(LOCAL_OWNER), [])
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                receipt = acquire(lib, LOCAL_OWNER, command("fallback"))
            note = lib.read_markdown(LOCAL_OWNER, receipt.document_id).decode()
            self.assertIn("Fallback content", note)
            self.assertIn("Partial capture", note)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"], "partial")


    def test_original_request_headers_and_bounded_timeouts(self) -> None:
        endpoint = "https://api.fxtwitter.com/2/thread/42"
        photo = "https://pbs.twimg.com/media/photo.jpg"
        with patch("docsrc.acquisition.tweet_fetch.fetch", return_value=b"fixture") as get:
            self.assertEqual(live_http(endpoint, limit=4096), b"fixture")
            get.assert_called_once_with(endpoint, 4096, "api.fxtwitter.com",
                allow_redirects=True, http_errors=True,
                user_agent="ingest-source/1.0 (local tweet archive)",
                accept="application/json", timeout=15, read_seconds=45)
        with patch("docsrc.acquisition.tweet_fetch.fetch", return_value=b"fixture") as get:
            self.assertEqual(live_http(photo, media=True, limit=1024), b"fixture")
            get.assert_called_once_with(photo, 1024, "pbs.twimg.com",
                allow_redirects=True, http_errors=True,
                user_agent="ingest-source/1.0 (local tweet archive)",
                accept="*/*", timeout=60, read_seconds=180)

    def test_failed_provider_paths_report_safe_underlying_errors(self) -> None:
        url = "https://x.com/fixture/status/42"
        def transport(endpoint, **kwargs):
            if endpoint.startswith("https://publish.twitter.com/"):
                raise HTTPError(endpoint, 403, "synthetic private response", None, None)
            raise NetworkFailure("api.fxtwitter.com: TLS certificate verification failed")
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                with self.assertRaisesRegex(ValueError,
                        r"before save: FxTwitter .*TLS certificate verification failed.*oEmbed \(HTTP 403\)") as error:
                    acquire(lib, LOCAL_OWNER, IntakeRequest("failure","reference",AdmissionPolicy.AUTO_SAVE,
                                                            AcquisitionRequest(url)))
                self.assertNotIn("synthetic private response", str(error.exception))
                self.assertEqual(lib.list(LOCAL_OWNER), [])
            focal = {"id":"42","url":url,"text":"Fixture recovery","lang":"en",
                     "author":{"screen_name":"fixture","name":"Fixture"}}
            raw = json.dumps({"code":200,"status":focal,"thread":[focal]}).encode()
            with patch("docsrc.acquisition.tweet.live_http", return_value=raw):
                receipt = acquire(lib, LOCAL_OWNER, IntakeRequest("failure","reference",AdmissionPolicy.AUTO_SAVE,
                                                                   AcquisitionRequest(url)))
                self.assertEqual(receipt.status, "saved")

if __name__ == "__main__":
    unittest.main()
