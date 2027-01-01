from contextlib import chdir
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import _source_web as web


class NativeProviderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        loader = importlib.machinery.SourceFileLoader("standalone_src", str(TOOLS / "_docsrc.py"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cls.core = importlib.util.module_from_spec(spec)
        sys.modules[loader.name] = cls.core
        loader.exec_module(cls.core)

    def test_focal_post_uses_live_thread_fetcher(self):
        url = "https://x.com/fixture/status/42"
        node = {"id": "42", "url": url, "text": "The post.", "author": {"screen_name": "fixture"}}
        def provider(endpoint, **kwargs):
            if endpoint.endswith("/2/thread/42"):
                return json.dumps({"code": 200, "status": node, "thread": [node]}).encode()
            raise AssertionError(endpoint)
        with tempfile.TemporaryDirectory() as temp, chdir(temp), patch.object(self.core, "live_http", provider):
            directory = Path(temp)
            (directory/".obsidian").mkdir()
            result = web.acquire(self.core, "public_focal_post", url, "en", directory)
            self.assertEqual(result["origin"], "https://api.fxtwitter.com/2/thread/42")
            raw = (directory / result["name"]).read_bytes()
            self.assertEqual(web.provider_text(self.core, result["name"], raw, url), ("The post.", "focal_post"))

    def test_browser_and_standalone_share_one_tweet_and_local_media(self):
        url = "https://x.com/example/status/42"
        photo = "https://pbs.twimg.com/media/example.jpg"
        image = b"\xff\xd8\xffsynthetic JPEG"
        video = "https://video.twimg.com/example.mp4"
        clip = b"\x00\x00\x00\x18ftypisomsynthetic MP4"
        node = {"id": "42", "url": url, "text": "First paragraph.\n\nSecond paragraph.",
                "author": {"screen_name": "example", "name": "Example Author"}, "lang": "en",
                "media": {"photos": [{"url": photo}], "videos": [{"url": video}]}, "quote": {"text": "Quoted words."}}
        def transport(endpoint, **kwargs):
            if kwargs.get("media"):
                return clip if endpoint == video else image
            self.assertTrue(endpoint.endswith("/2/thread/42"))
            return json.dumps({"code": 200, "status": node, "thread": [node]}).encode()

        with tempfile.TemporaryDirectory() as temp, chdir(temp), patch.object(self.core, "live_http", transport):
            root = Path(temp)
            (root / ".obsidian").mkdir()
            paths = []
            canonical_digests = []
            for i, locator in enumerate((url, url.replace("x.com", "twitter.com"))):
                folder = root / str(i)
                folder.mkdir()
                web.acquire(self.core, "public_focal_post", locator, "en", folder)
                (folder / "descriptor.json").write_text(json.dumps({
                    "profile": "web", "source": "post.json", "source_id": "42", "source_url": locator,
                    "retrieval": "complete", "capture_binding": "sha256:" + "1"*64,
                    "page_metadata": {"metadata": {"title": f"({i}) Volatile browser title"}},
                }))
                cmd = [str(TOOLS/"docget"), "machine", "bundle", "--vault-id", "scratch",
                       "--policy-ref", "private", "--request-id", str(i), "--", str(folder/"descriptor.json")]
                receipt = json.loads(subprocess.check_output(cmd))
                paths.append(receipt["outputs"][-1]["vault_relative_path"])
                canonical_digests.append(hashlib.sha256((root / paths[-1]).read_bytes()).hexdigest())
                snapshot = receipt["outputs"][-1]
                self.assertEqual(snapshot["sha256"], "sha256:" + hashlib.sha256((root/snapshot["snapshot_path"]).read_bytes()).hexdigest())
            self.assertEqual(paths[0], paths[1])
            self.assertEqual(canonical_digests[0], canonical_digests[1])
            settings = self.core.live_tweet_settings(root)
            standalone = self.core.LiveTweetFetcher(root, settings).fetch(url)
            self.assertEqual(self.core.live_save_data(root, standalone, settings), paths[0])
            note = root / paths[0]
            self.assertEqual(note.name, "@example — First paragraph. Second paragraph.md")
            self.assertEqual(list((root/"reference/tweets/posts").glob("*.md")), [note])
            meta, body = self.core.parse_frontmatter_rich(note)
            self.assertEqual(meta["tweet_url"], url)
            self.assertNotIn("source_url", meta)
            self.assertTrue(body.lstrip().startswith(node["text"]))
            self.assertNotIn("# Tweet by ", body)
            self.assertIn("Quoted words.", body)
            self.assertTrue(body.rstrip().endswith("[View source](" + url + ")"))
            self.assertEqual(self.core.extract_main_tweet_text(note), node["text"])
            asset = "reference/tweets/assets/" + hashlib.sha256(image).hexdigest() + ".jpg"
            self.assertIn("![[" + asset, body)
            self.assertEqual((root/asset).read_bytes(), image)
            movie = "reference/tweets/assets/" + hashlib.sha256(clip).hexdigest() + ".mp4"
            self.assertIn("![[" + movie, body)
            self.assertEqual((root/movie).read_bytes(), clip)

    def test_existing_bridge_notes_are_reused_and_edits_stay_local(self):
        url = "https://x.com/example/status/42"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/".obsidian").mkdir()
            paths = self.core.ensure_layout(root)
            index = paths["state"]/"machine"/"web-projections"
            index.mkdir(parents=True)
            # Reproduce two notes from the former content-hash writer for one status.
            old_paths = set()
            for prefix in ("A", "B"):
                properties = {"type": "tweet", "source_type": "tweet", "source_url": url, "tweet_url": url,
                              "coverage": "browser_snapshot"}
                def old_render(values):
                    return self.core.frontmatter(list(values.items())) + "\nOld browser text."
                suffix = hashlib.sha256(old_render(properties).encode()).hexdigest()[:20]
                old = paths["tweet_posts"] / f"{prefix}-{suffix}.md"
                timestamp = {"captured_at": "2026-01-01T00:00:00Z"}
                old.write_text(old_render(properties | timestamp))
                self.core.web_tweet_marker(root, paths, old).write_text(json.dumps(timestamp))
                old_paths.add(old)
            folder = root/"incoming"
            folder.mkdir()
            (folder/"browser.txt").write_text("New browser text.")
            desc = {"profile": "web", "source": "browser.txt", "source_id": "42", "source_url": url,
                    "retrieval": "not_requested", "capture_binding": "sha256:" + "1"*64}
            descriptor = folder/"descriptor.json"
            descriptor.write_text(json.dumps(desc))
            def save(request):
                cmd = [str(TOOLS/"docget"), "machine", "bundle", "--vault-id", "scratch", "--policy-ref", "private",
                       "--request-id", request, "--", str(descriptor)]
                return json.loads(subprocess.check_output(cmd, cwd=root))["outputs"][-1]
            result = save("new")
            note = root/result["vault_relative_path"]
            self.assertIn(note, old_paths)
            self.assertNotIn("# Tweet by ", note.read_text())
            self.assertIn("New browser text.", note.read_text())
            self.assertNotIn("source_url:", note.read_text())
            note.write_text(note.read_text() + "\nPersonal vault annotation.\n")
            second = save("repeat")
            self.assertEqual(second["vault_relative_path"], result["vault_relative_path"])
            self.assertIn("Personal vault annotation.", note.read_text())
            self.assertNotIn("Personal vault annotation.", (root/second["snapshot_path"]).read_text())
            self.assertEqual(set(paths["tweet_posts"].glob("*.md")), old_paths)

    def test_only_a_readable_caption_track_creates_a_transcript(self):
        url = "https://youtu.be/abcdefghijk"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".obsidian").mkdir()
            desc = {"profile": "web", "source_id": "test-video", "source_url": url,
                    "capture_binding": "sha256:" + "a"*64}
            def save(key, files, retrieval, **extra):
                folder = root / key
                folder.mkdir()
                for name, content in files.items():
                    (folder / name).write_text(content)
                first, *others = files
                path = folder / "descriptor.json"
                path.write_text(json.dumps(dict(desc, source=first, attachments=others, retrieval=retrieval, **extra)))
                return subprocess.run([str(TOOLS/"docget"), "machine", "bundle", "--vault-id", "scratch",
                                       "--policy-ref", "private", "--request-id", key, "--", str(path)],
                                      cwd=root, capture_output=True)
            for key, files, retrieval in (
                ("failed", {"metadata.txt": '{"title":"A video"}'}, "failed"),
                ("invalid", {"creator.vtt": "WEBVTT\n\nNOTE no cues"}, "complete"),
                ("missing", {"metadata.txt": "Only metadata"}, "complete"),
            ):
                self.assertNotEqual(save(key, files, retrieval).returncode, 0)
            self.assertFalse(list(root.glob("reference/transcripts/**/*.md")))
            self.assertFalse(list(root.glob("reference/transcripts/raw/**/*.*")))
            for key, files, retrieval, extra in (
                ("bookmark", {"bookmark.txt": url}, "not_requested", {}),
                ("selection", {"browser.txt": "Selected words"}, "not_requested", {"snapshot_scope": "selection"}),
                ("paired", {"browser.txt": "Selected words", "creator.vtt":
                             "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nSubtitle words."},
                 "complete", {"snapshot_scope": "selection"}),
            ):
                result = save(key, files, retrieval, **extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                note = json.loads(result.stdout)["outputs"][-1]["vault_relative_path"]
                self.assertTrue(note.startswith("reference/websites/"))
                if key != "bookmark":
                    self.assertTrue((root/note).read_text().rstrip().endswith("Selected words"))
            self.assertFalse(list(root.glob("reference/transcripts/**/*.md")))

    def test_downloads_only_creator_or_automatic_subtitles(self):
        video = "abcdefghijk"
        url = f"https://youtu.be/{video}"
        for key, filename, flag in (("subtitles", "creator.vtt", "--write-subs"),
                                    ("automatic_captions", "automatic.vtt", "--write-auto-subs")):
            calls = []
            def command(args, capture=False):
                calls.append(args)
                if "--dump-single-json" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"id": video, key: {"en-US": []}}))
                self.assertIn(flag, args)
                path = Path(args[args.index("--output") + 1]).parent / (video + ".en-US.vtt")
                path.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nSubtitle words.\n")
                return subprocess.CompletedProcess(args, 0, "")
            with self.subTest(key=key), tempfile.TemporaryDirectory() as temp, patch.object(self.core, "run", command):
                directory = Path(temp)
                result = web.acquire(self.core, "public_caption_track", url, "en", directory)
                self.assertEqual(result["name"], filename)
                self.assertEqual(result["language"], "en-US")
                self.assertEqual(web.provider_text(self.core, filename, (directory / filename).read_bytes(), url),
                                 ("Subtitle words.", "caption_track"))
                self.assertEqual(len(calls), 2)
                for call in calls:
                    self.assertEqual(call[0], "yt-dlp")
                    self.assertIn("--skip-download", call)
                    self.assertEqual(call[-1], "https://www.youtube.com/watch?v=" + video)
