"""Offline native screenshot and canonical identity integration fixtures."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from docsrc.acquisition.images import extract_vision
from docsrc.acquisition.vision import decode_model_json
from docsrc.core.commands import Actor, Conflict, CoreError, IntegrityError, IntakeRequest, LOCAL_OWNER, MultiReceipt
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, sha256


def png(color: int = 255, width: int = 32, height: int = 32) -> bytes:
    def chunk(kind: bytes, value: bytes) -> bytes:
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))
    pixels = (b"\x00" + bytes([color, color, color]) * width) * height
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width,height,8,2,0,0,0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


MODEL = "fixture/vision"
CREATED = "2024-03-02T12:30:00+00:00"
LOCAL_MINUTE = datetime.fromisoformat(CREATED).astimezone().strftime("%Y-%m-%dT%H:%M")
FOCAL_TEXT = "A sufficiently substantial identical tweet text for conservative identity comparison."
LONG_FOCAL_TEXT = FOCAL_TEXT + " Additional distinctive details establish a strong exact-text comparison without an absolute screenshot date."
URL = "https://x.com/fixture/status/42"


def post(text: str = FOCAL_TEXT, handle: str = "@fixture", **fields) -> dict:
    return {"author": "Fixture Writer", "handle": handle, "timestamp": LOCAL_MINUTE,
            "timestamp_raw": LOCAL_MINUTE.replace("T", " "), "text": text,
            "relation": "primary", "media": [], "conversation_context": [], "quoted_tweet": None,
            "is_partial": False, **fields}


def vision_response(result: dict) -> bytes:
    return json.dumps({"choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}]},
                      indent=2).encode()


class ScreenshotIntakeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.state = root / "state"
        self.notes = root / "notes"
        initialize(self.state, self.notes)
        self.env = patch.dict(os.environ, {"OPENROUTER_API_KEY": "fixture-key"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def image_request(self, key, data, *, name="capture.png", profile="tweet-screenshot", model=MODEL, reprocess=False):
        return IntakeRequest(key, "reference", AdmissionPolicy.AUTO_SAVE,
                             AcquisitionRequest(file=Artifact("original", name, "image/png", data),
                                                profile=profile, vision_model=model, reprocess=reprocess))

    def live_request(self, key, *, status="42", reprocess=False):
        return IntakeRequest(key, "reference", AdmissionPolicy.AUTO_SAVE,
                             AcquisitionRequest(f"https://x.com/fixture/status/{status}", reprocess=reprocess))

    def live_transport(self, endpoint, *, text=FOCAL_TEXT, **kwargs):
        sid = endpoint.rsplit("/", 1)[-1]
        node = {"id": sid, "url": f"https://x.com/fixture/status/{sid}", "text": text,
                "lang": "en", "created_at": CREATED,
                "author": {"screen_name": "fixture", "name": "Fixture Writer"}}
        return json.dumps({"code": 200, "status": node, "thread": [node]}).encode()

    def test_post_attribution_uses_author_only_and_exact_handles(self):
        from docsrc.acquisition.tweet_render import attributed_post

        common = {"name": "Fixture Writer", "focal_handle": "fixture"}
        self.assertEqual(attributed_post("Earlier post.", handle="fixture", **common),
                         "**@fixture**\n\nEarlier post.")
        self.assertEqual(attributed_post("Final reply.", handle="fixture", focal=True, **common),
                         "**@fixture**\n\nFinal reply.")
        self.assertEqual(attributed_post("Different account.\n\n> Nested quotation.",
                                         handle="fixtur", **common),
                         "> **@fixtur**\n>\n> Different account.\n>\n> > Nested quotation.")

    def test_existing_screenshot_is_rerendered_without_reacquisition_or_version_change(self):
        from docsrc.acquisition.screenshot import render_screenshot_body_legacy
        from docsrc.core import author_views, semantic_notes
        from docsrc.core.semantic import Taxonomy,Topic
        from docsrc.core.semantic_registry import SemanticRegistry
        from docsrc.core.tweet_presentation import render_note
        earlier=post("Own first post",timestamp=None,timestamp_raw="3h")
        other=post("Other participant","@other",timestamp=None,timestamp_raw="2h")
        focal=post("Own final post",conversation_context=[earlier,other])
        response=vision_response({"scene":"conversation","tweets":[focal]})
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.acquisition.images._hosted_response",return_value=response),patch(
                    "docsrc.acquisition.images.render_screenshot_body",side_effect=render_screenshot_body_legacy):
                receipt=acquire(lib,LOCAL_OWNER,self.image_request("old-style",png())).items[0]
            accepted=lib.read_markdown(LOCAL_OWNER,receipt.document_id)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["metadata"]["title"],"Own final post")
            self.assertIn(b"> Own final post",accepted)
            expected=render_note(lib,receipt.version_id,accepted)
            self.assertIn(b"\nOwn first post\n",expected)
            self.assertIn(b"\n> Other participant\n",expected)
            self.assertIn(b"\nOwn final post\n",expected)
            self.assertIn(b"> **@other**\n", expected)
            self.assertNotIn(" — selected post**".encode(), expected)
            self.assertNotIn(" — conversation context**".encode(), expected)
            content=expected.split(b"\n---\n\n",1)[1]
            self.assertLess(content.index(b"Own first post"),content.index(b"Other participant"))
            self.assertLess(content.index(b"Other participant"),content.index(b"Own final post"))
            # The explicit repair must work before any semantic indexing.
            with patch("docsrc.acquisition.images._hosted_response",side_effect=AssertionError("no inference")):
                first=author_views.refresh(lib,"reference",enable=True,refresh_notes=True)
                again=author_views.refresh(lib,"reference",enable=True,refresh_notes=True)
            self.assertEqual(first["tweet_notes_checked"],1)
            self.assertEqual(first["tweet_notes_updated"],1)
            self.assertEqual(first["tweet_notes_unmatched"],0)
            self.assertEqual(again["tweet_notes_updated"],0)
            self.assertEqual(again["tweet_notes_unchanged"],1)
            self.assertEqual((self.notes/receipt.markdown_path).read_bytes(),expected)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,receipt.document_id),accepted)
            self.assertEqual(tuple(db.execute("SELECT taxonomy_revision,job_id FROM semantic_note_projections").fetchone()),(None,None))
            reg=SemanticRegistry(db)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["published"],0)
            self.assertEqual(db.execute("SELECT count(*) FROM semantic_jobs").fetchone()[0],0)
            topic=Topic("a"*32,"example","Example","Example research topic")
            revision=reg.replace_taxonomy(LOCAL_OWNER,"reference",0,Taxonomy((topic,)))
            job=reg.claim(LOCAL_OWNER,"reference",revision,(receipt.version_id,),"mock")
            reg.complete(LOCAL_OWNER,"reference",job.id,{"documents":[
                {"version_id":receipt.version_id,"topic_ids":[topic.id],"summary":"Example summary."}]})
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["pending_publication"],1)
            from docsrc.core.semantic_pipeline import publish_pending
            with patch("docsrc.core.tweet_presentation.render_note",return_value=accepted):
                publication=publish_pending(lib,LOCAL_OWNER,"reference")
            self.assertEqual(publication["published"],1)
            self.assertEqual(publication["pending"],0)
            with patch("docsrc.acquisition.images._hosted_response",side_effect=AssertionError("no inference")):
                refreshed=author_views.refresh(lib,"reference",enable=True,refresh_notes=True)
            self.assertEqual(refreshed["tweet_notes_updated"],1)
            visible=(self.notes/receipt.markdown_path).read_bytes()
            self.assertIn(b"\nOwn final post\n",visible)
            self.assertIn(b"\n> Other participant\n",visible)
            self.assertIn(b'"example"',visible)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,receipt.document_id),accepted)
            self.assertEqual(len(lib.versions(LOCAL_OWNER,receipt.document_id)),1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],1)
            self.assertEqual(author_views.restore_notes(lib,"reference")["note_projections_restored"],1)
            self.assertEqual((self.notes/receipt.markdown_path).read_bytes(),accepted)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["pending_publication"],1)

    def test_original_conversation_focal_selection_and_date_evidence(self):
        parent = post("Earlier conversation context", "@parent", timestamp=None, timestamp_raw="15h",
                      relation="primary")
        nested = post("Selected bottom focal post", "@selected",
                      quoted_tweet=post("Embedded quote", "@quoted", timestamp="2024-03-02", timestamp_raw="Mar 2"))
        parent["conversation_context"] = [nested]
        raw = vision_response({"scene": "conversation", "tweets": [parent]})
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.images._hosted_response", return_value=raw) as transport:
            lib = Library(i, db)
            saved = acquire(lib, LOCAL_OWNER, self.image_request("detail", png()))
            self.assertIsInstance(saved, MultiReceipt)
            self.assertEqual(len(saved.items), 1)
            receipt = saved.items[0]
            note = lib.read_markdown(LOCAL_OWNER, receipt.document_id)
            self.assertIn(b"Selected bottom focal post", note)
            self.assertIn(b"Earlier conversation context", note)
            self.assertIn(b"Embedded quote", note)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["metadata"]["authors"], ["Fixture Writer (@selected)"])
            projection = json.loads(lib.read_artifact(LOCAL_OWNER, receipt.document_id, receipt.version_id,
                                                       "screenshot_projection", "primary.json"))
            self.assertIsNone(projection["quoted_tweet"]["timestamp"])
            self.assertEqual(projection["author_key"], "selected")
            response_name = "vision-" + sha256(raw) + ".json"
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, receipt.document_id, receipt.version_id,
                                               "vision_response", response_name), raw)
            self.assertEqual(transport.call_count, 1)
            payload = json.loads(transport.call_args.args[0].data)
            self.assertEqual(payload["max_tokens"], 4096)
            self.assertEqual(payload["model"], MODEL)
            self.assertIn("FOCAL-TWEET RULE", payload["messages"][0]["content"][0]["text"])
            self.assertIn("MULTI-POST EXTENSION", payload["messages"][0]["content"][0]["text"])

    def test_multi_output_recovery_and_exact_input_cache(self):
        data = png(23)
        response = vision_response({"scene": "timeline", "tweets": [
            post("First independent card", "@first", timestamp=None, timestamp_raw="2h"),
            post("Second independent card", "@second", timestamp=None, timestamp_raw="3h"),
        ]})
        command = self.image_request("timeline", data)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            real_save = lib.save
            count = 0
            def interrupted(*args, **kwargs):
                nonlocal count
                count += 1
                if count == 2:
                    raise OSError("fixture interruption")
                return real_save(*args, **kwargs)
            with patch("docsrc.acquisition.images._hosted_response", return_value=response) as transport:
                with patch.object(lib, "save", side_effect=interrupted):
                    with self.assertRaisesRegex(IntegrityError, "1/2 outputs"):
                        acquire(lib, LOCAL_OWNER, command)
                transport.assert_called_once()
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 1)
            self.assertEqual(db.execute("SELECT count(*) FROM acquisition_groups WHERE completed_at IS NULL").fetchone()[0], 1)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.images._hosted_response", side_effect=AssertionError("must not reprocess")):
                result = acquire(lib, LOCAL_OWNER, command)
                self.assertEqual(len(result.items), 2)
                self.assertEqual(acquire(lib, LOCAL_OWNER, command), result)
                duplicate = acquire(lib, LOCAL_OWNER, self.image_request("renamed", data, name="renamed.png"))
                self.assertEqual(duplicate.status, "duplicate")
                self.assertEqual([r.version_id for r in result.items], [r.version_id for r in duplicate.items])
                with self.assertRaises(Conflict):
                    acquire(lib, LOCAL_OWNER, self.image_request("timeline", png(24)))
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 2)
            self.assertEqual(db.execute("SELECT count(DISTINCT path) FROM artifacts WHERE role='original'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM acquisition_groups WHERE completed_at IS NULL").fetchone()[0], 0)
            self.assertEqual(list(i.work.iterdir()), [])
            for receipt in result.items:
                self.assertEqual(lib.read_artifact(LOCAL_OWNER, receipt.document_id, receipt.version_id,
                                                   "original", "capture.png"), data)
                self.assertIsNone(next(x for x in lib.list(LOCAL_OWNER) if x["document_id"] == receipt.document_id)["metadata"]["published_at"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_screenshot_first_overlap_and_live_promotion(self):
        first_image, overlap = png(25), png(26)
        response = vision_response({"scene": "conversation", "tweets": [post()]})
        context = post("Richer conversation evidence", "@other", timestamp=None, timestamp_raw="3h")
        second_response = vision_response({"scene": "conversation", "tweets": [post(conversation_context=[context])]})
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.images._hosted_response", side_effect=[response, second_response]):
                first = acquire(lib, LOCAL_OWNER, self.image_request("first", first_image)).items[0]
                second = acquire(lib, LOCAL_OWNER, self.image_request("overlap", overlap)).items[0]
            self.assertEqual(first.document_id, second.document_id)
            self.assertTrue(Path(first.markdown_path).name.startswith("@fixture — "))
            self.assertIn(b"Richer conversation evidence", lib.read_markdown(LOCAL_OWNER, first.document_id))
            with patch("docsrc.acquisition.tweet.live_http", side_effect=self.live_transport):
                live = acquire(lib, LOCAL_OWNER, self.live_request("live"))
                self.assertEqual(live.document_id, first.document_id)
                self.assertEqual(live.markdown_path, first.markdown_path)
                refresh = acquire(lib, LOCAL_OWNER, self.live_request("refresh", reprocess=True))
                self.assertEqual(refresh.version_id, live.version_id)
            records = lib.list(LOCAL_OWNER)
            self.assertEqual(len(records), 1)
            self.assertEqual((records[0]["namespace"], records[0]["external_id"]), ("tweet_status", "42"))
            self.assertEqual(db.execute("SELECT count(*) FROM document_aliases WHERE document_id=?", (first.document_id,)).fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM artifacts WHERE version_id=? AND role='original'", (live.version_id,)).fetchone()[0], 2)
            body = lib.read_markdown(LOCAL_OWNER, live.document_id).decode()
            self.assertIn("Screenshot evidence", body)
            for data in (first_image, overlap):
                self.assertIn(sha256(data), body)
            self.assertIn(b"Richer conversation evidence",
                          lib.read_markdown(LOCAL_OWNER, live.document_id, version_id=second.version_id))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_live_first_keeps_live_text_and_rejects_ambiguous_matches(self):
        response = vision_response({"scene": "conversation", "tweets": [post()]})
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=self.live_transport):
                live = acquire(lib, LOCAL_OWNER, self.live_request("live"))
            original = lib.read_markdown(LOCAL_OWNER, live.document_id).decode().split("\n---\n\n", 1)[1]
            with patch("docsrc.acquisition.images._hosted_response", return_value=response):
                shot = acquire(lib, LOCAL_OWNER, self.image_request("shot", png(27))).items[0]
            self.assertEqual(shot.document_id, live.document_id)
            body = lib.read_markdown(LOCAL_OWNER, live.document_id).decode().split("\n---\n\n", 1)[1]
            self.assertTrue(body.startswith(original.rstrip()))
            # Different verified status IDs never merge, even with identical text.
            with patch("docsrc.acquisition.tweet.live_http", side_effect=self.live_transport):
                other = acquire(lib, LOCAL_OWNER, self.live_request("other", status="43"))
            self.assertNotEqual(other.document_id, live.document_id)
            with patch("docsrc.acquisition.images._hosted_response", return_value=response):
                ambiguous = acquire(lib, LOCAL_OWNER, self.image_request("ambiguous", png(28))).items[0]
            self.assertNotIn(ambiguous.document_id, {live.document_id, other.document_id})
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 3)
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["namespace"], "tweet_screenshot")

    def test_undated_screenshot_first_promotes_and_retains_shareable_original(self):
        data = png(81)
        response = vision_response({"scene": "conversation", "tweets": [
            post(LONG_FOCAL_TEXT, timestamp=None, timestamp_raw="3h")]})
        def transport(endpoint, **kwargs):
            return self.live_transport(endpoint, text=LONG_FOCAL_TEXT, **kwargs)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.images._hosted_response", return_value=response):
                shot = acquire(lib, LOCAL_OWNER, self.image_request("undated-shot", data)).items[0]
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                live = acquire(lib, LOCAL_OWNER, self.live_request("dated-live"))
                refreshed = acquire(lib, LOCAL_OWNER, self.live_request("refresh-live", reprocess=True))
            self.assertEqual((live.document_id, live.markdown_path), (shot.document_id, shot.markdown_path))
            self.assertEqual(refreshed.document_id, shot.document_id)
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 1)
            row = db.execute("SELECT * FROM tweet_match_index WHERE document_id=?", (live.document_id,)).fetchone()
            self.assertEqual((row["status_id"], row["timestamp_date"]), ("42", LOCAL_MINUTE[:10]))
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, live.document_id, refreshed.version_id,
                                               "original", "capture.png"), data)
            self.assertIn(b"Screenshot evidence", lib.read_markdown(LOCAL_OWNER, live.document_id))
            self.assertIn(sha256(data).encode(), lib.read_markdown(LOCAL_OWNER, live.document_id))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_live_first_undated_screenshot_and_competing_native_statuses(self):
        response = vision_response({"scene": "conversation", "tweets": [
            post(LONG_FOCAL_TEXT, timestamp=None, timestamp_raw="3h")]})
        def transport(endpoint, **kwargs):
            return self.live_transport(endpoint, text=LONG_FOCAL_TEXT, **kwargs)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                live = acquire(lib, LOCAL_OWNER, self.live_request("live-a"))
            with patch("docsrc.acquisition.images._hosted_response", return_value=response):
                shot = acquire(lib, LOCAL_OWNER, self.image_request("shot-a", png(82))).items[0]
            self.assertEqual(live.document_id, shot.document_id)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, live.document_id, shot.version_id,
                                               "original", "capture.png"), png(82))
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                other = acquire(lib, LOCAL_OWNER, self.live_request("live-b", status="43"))
            self.assertNotEqual(other.document_id, live.document_id)
            with patch("docsrc.acquisition.images._hosted_response", return_value=response):
                ambiguous = acquire(lib, LOCAL_OWNER, self.image_request("shot-b", png(83))).items[0]
            self.assertNotIn(ambiguous.document_id, {live.document_id, other.document_id})
            # Even a single undated candidate cannot absorb a new status if
            # its text also fits other registered statuses.
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                third = acquire(lib, LOCAL_OWNER, self.live_request("live-c", status="44"))
            self.assertNotIn(third.document_id, {live.document_id, other.document_id, ambiguous.document_id})
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 4)

    def test_undated_matching_requires_exact_complete_unambiguous_focal_text(self):
        from docsrc.acquisition.tweet_identity import undated_tweet_text_match
        from docsrc.acquisition.images import screenshot_match
        dated = dict(screenshot_match(post(LONG_FOCAL_TEXT)), status_id="42")
        undated = screenshot_match(post(LONG_FOCAL_TEXT, timestamp=None, timestamp_raw="3h"))
        self.assertTrue(undated_tweet_text_match(dated, undated))
        for change in ({"text": FOCAL_TEXT}, {"text": LONG_FOCAL_TEXT.lower()},
                       {"text": LONG_FOCAL_TEXT + " https://x.com/a/status/99"},
                       {"author_key": "other"}, {"timestamp_date": "2024-03-03"}):
            self.assertFalse(undated_tweet_text_match(dated, dict(undated, **change)))
        def transport(endpoint, **kwargs):
            return self.live_transport(endpoint, text=LONG_FOCAL_TEXT, **kwargs)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.tweet.live_http", side_effect=transport):
                live = acquire(lib, LOCAL_OWNER, self.live_request("live"))
            partial = post(LONG_FOCAL_TEXT, timestamp=None, timestamp_raw="3h", is_partial=True)
            with patch("docsrc.acquisition.images._hosted_response",
                       return_value=vision_response({"scene": "conversation", "tweets": [partial]})):
                shot = acquire(lib, LOCAL_OWNER, self.image_request("partial", png(84))).items[0]
            self.assertNotEqual(shot.document_id, live.document_id)
            card = post(LONG_FOCAL_TEXT, timestamp=None, timestamp_raw="3h")
            response = vision_response({"scene": "timeline", "tweets": [card, card]})
            with patch("docsrc.acquisition.images._hosted_response", return_value=response):
                split = acquire(lib, LOCAL_OWNER, self.image_request("ambiguous-cards", png(85)))
            self.assertEqual(len({r.document_id for r in split.items}), 2)
            self.assertNotIn(live.document_id, {r.document_id for r in split.items})

    def test_distinct_timeline_posts_are_not_collapsed(self):
        response = vision_response({"scene": "timeline", "tweets": [post(), post()]})
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.images._hosted_response", return_value=response):
            lib = Library(i, db)
            result = acquire(lib, LOCAL_OWNER, self.image_request("cards", png(29)))
            self.assertEqual(len({r.document_id for r in result.items}), 2)
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 2)

    def test_clipping_and_explicit_hosted_authorization(self):
        data = png(30)
        response = vision_response({"kind": "book_excerpt", "classification_evidence": "visible book page",
                                    "clipping": {"text": "Visible excerpt", "author": "Visible Writer",
                                                 "work": "Visible Book", "page": "17", "is_partial": True}})
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.images._hosted_response", return_value=response) as transport:
            lib = Library(i, db)
            with self.assertRaisesRegex(CoreError, "explicit"):
                acquire(lib, LOCAL_OWNER, self.image_request("no-model", data, model=None))
            with self.assertRaisesRegex(CoreError, "not authorized"):
                acquire(lib, Actor("capture", frozenset({"reference"}), True), self.image_request("unauthorized", data))
            transport.assert_not_called()
            saved = acquire(lib, LOCAL_OWNER, self.image_request("clipping", data, profile="clipping")).items[0]
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"], "excerpt")
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["metadata"]["authors"], ["Visible Writer"])
            self.assertIn(b"Visible excerpt", lib.read_markdown(LOCAL_OWNER, saved.document_id))
            transport.assert_called_once()

    def test_explicit_model_chain_fallback_and_replay(self):
        response = vision_response({"scene": "conversation", "tweets": [post()]})
        chain = MODEL + ",fixture/fallback"
        command = self.image_request("fallback", png(45), model=chain)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.images._hosted_response",
                       side_effect=[b'{"choices":[]}', response]) as transport:
                saved = acquire(lib, LOCAL_OWNER, command)
                self.assertEqual(acquire(lib, LOCAL_OWNER, command), saved)
                self.assertEqual([json.loads(c.args[0].data)["model"] for c in transport.call_args_list],
                                 [MODEL, "fixture/fallback"])
            receipt = saved.items[0]
            audit = json.loads(lib.read_artifact(LOCAL_OWNER, receipt.document_id, receipt.version_id,
                                                "vision_attempts", "vision-chain.json"))
            self.assertEqual(audit["attempts"][-1]["model"], "fixture/fallback")
            self.assertEqual(audit["attempts"][-1]["outcome"], "accepted")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, receipt.document_id, receipt.version_id,
                                              "vision_response", "vision-" + sha256(response) + ".json"), response)

    def test_explicit_model_chain_does_not_fall_back_after_uncertain_transport(self):
        command = self.image_request("chain-timeout", png(46), model=MODEL + ",fixture/fallback")
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.images._hosted_response",
                       side_effect=TimeoutError("lost response")) as transport:
                with self.assertRaises(CoreError):
                    acquire(lib, LOCAL_OWNER, command)
                with self.assertRaisesRegex(CoreError, "new request ID"):
                    acquire(lib, LOCAL_OWNER, command)
                transport.assert_called_once()

    def test_vision_uncertain_attempt_does_not_repeat_paid_call(self):
        command = self.image_request("bad", png(31))
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.images._hosted_response", return_value=b'{"choices": []}') as transport:
                with self.assertRaises(CoreError):
                    acquire(lib, LOCAL_OWNER, command)
                with self.assertRaisesRegex(CoreError, "new request ID"):
                    acquire(lib, LOCAL_OWNER, command)
                transport.assert_called_once()
            self.assertEqual(lib.list(LOCAL_OWNER), [])

    def test_original_ocr_path_and_no_implicit_hosted_call(self):
        data = png(32)
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.image_io.shutil.which", return_value="/usr/bin/mac-ocr"), patch("docsrc.acquisition.image_io.run") as runner:
            runner.return_value.stdout = "Local fixture OCR"
            lib = Library(i, db)
            with patch("docsrc.acquisition.images._hosted_response", side_effect=AssertionError("OCR is local")):
                command = self.image_request("ocr", data, profile="image", model=None)
                result = acquire(lib, LOCAL_OWNER, command)
                self.assertIn(b"Local fixture OCR", lib.read_markdown(LOCAL_OWNER, result.document_id))
                self.assertEqual(acquire(lib, LOCAL_OWNER, command), result)
                runner.assert_called_once()
                self.assertEqual(runner.call_args.args[0][0], "mac-ocr")
                with self.assertRaises(ValueError):
                    acquire(lib, LOCAL_OWNER, self.image_request("fake", b"not an image", profile="image", model=None))

    @unittest.skipUnless(shutil.which("tesseract") and not shutil.which("mac-ocr"), "Tesseract not selected")
    def test_real_local_ocr_truthful_blank_image(self):
        data = png(255, width=400, height=200)
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            result = acquire(lib, LOCAL_OWNER, self.image_request("blank", data, profile="image", model=None))
            self.assertEqual(lib.list(LOCAL_OWNER)[0]["coverage"], "image")
            self.assertIn(b"No text recognized", lib.read_markdown(LOCAL_OWNER, result.document_id))
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, result.document_id, result.version_id,
                                               "original", "capture.png"), data)

    def test_original_decoder_preserves_distinct_object_failure(self):
        self.assertEqual(decode_model_json('{"tweets":[]} {"tweets":[]}')[0], {"tweets": []})
        with self.assertRaises(ValueError):
            decode_model_json('{"tweets":[]} {"tweets":[1]}')


if __name__ == "__main__":
    unittest.main()
