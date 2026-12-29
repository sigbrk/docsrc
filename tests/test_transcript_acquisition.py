"""Native media acquisition fixtures: real FFmpeg, no live video/model calls."""
from __future__ import annotations

from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

from docsrc.acquisition import media_native, transcripts
from docsrc.acquisition.native_io import NativeOutputLimit, NativeProcessError, bounded_stdout
from docsrc.core.commands import Conflict, CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, sha256

VIDEO = "abcdefghijk"
URL = "https://www.youtube.com/watch?v=" + VIDEO
VTT = b"WEBVTT\nKind: captions\nLanguage: en\n\n00:00:01.000 --> 00:00:03.000\nWe will begin\n\n00:00:02.000 --> 00:00:04.000\nwill begin today\n\n00:00:08.000 --> 00:00:09.000\nNext point\n"
TRANSCRIPT = b'{ "text": "Local fixture speech.", "language": "en", "segments": [{"start":0.0,"end":0.75,"text":"Local fixture speech."}] }\n'
MEDIA_TOOLS = shutil.which("ffmpeg") and shutil.which("ffprobe")


def wav_bytes() -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\x00\x00"*8000)
    return out.getvalue()


class TranscriptIntakeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.notes = self.root / "notes"
        initialize(self.state, self.notes)
        model = self.root / "fixture-model"
        model.mkdir()
        (model / "config.json").write_text('{"model_type":"whisper"}')
        (model / "model.safetensors").write_bytes(b"synthetic model weights, never loaded")
        self.model = model
        self.env = patch.dict(os.environ, {"DOCSRC_WHISPER_MODEL": str(model), "DOCSRC_WHISPER_MODEL_ID": "fixture-whisper", "DOCSRC_YOUTUBE_COOKIES_FILE":""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def command(self, key, **options):
        return IntakeRequest(key, "reference", AdmissionPolicy.AUTO_SAVE, AcquisitionRequest(**options))

    def info(self, lib, receipt, name):
        return json.loads(lib.read_artifact(LOCAL_OWNER, receipt.document_id, receipt.version_id, "provenance", name))

    def test_original_creator_priority_and_safe_native_command(self):
        self.assertEqual(media_native.choose_caption({"subtitles":{"en-GB":[]}, "automatic_captions":{"en":[]}}),
                         ("manual","en-GB"))
        self.assertEqual(media_native.choose_caption({"subtitles":{"it":[]}, "automatic_captions":{"en-orig":[]}}),
                         ("auto","en-orig"))
        self.assertIsNone(media_native.choose_caption({"subtitles":{"de":[]}}))
        for locator in (URL, "https://youtu.be/"+VIDEO, "https://www.youtube.com/shorts/"+VIDEO,
                        "https://www.youtube-nocookie.com/embed/"+VIDEO):
            self.assertEqual(media_native.video_id(locator), VIDEO)
        for locator in ("https://youtube.com.evil.example/watch?v="+VIDEO, "https://youtube.com:8080/watch?v="+VIDEO,
                        "https://youtu.be/invalid", "https://user:pass@youtube.com/watch?v="+VIDEO):
            with self.assertRaises(ValueError):
                media_native.video_id(locator)

    def test_caption_retrieval_exact_bytes_and_native_identity_cache(self):
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            self.assertEqual(argv[0], "yt-dlp")
            self.assertIn("--skip-download", argv)
            self.assertIn("--ignore-no-formats-error", argv)
            self.assertIn("--no-playlist", argv)
            self.assertIn("--ignore-config", argv)
            self.assertIn("--no-cookies-from-browser", argv)
            self.assertIn("--no-cookies", argv)
            self.assertNotIn("--cookies", argv)
            self.assertEqual(argv[-1], URL)
            self.assertNotIn("-x", argv)
            self.assertNotIn("--write-auto-subs", argv)
            if "--dump-single-json" in argv:
                return json.dumps({"id": VIDEO, "title":"Fixture lecture", "channel":"Fixture Channel",
                                   "upload_date":"20240102", "subtitles":{"en-US":[]},
                                   "automatic_captions":{"en":[]}, "duration":7201,
                                   "formats":[{"url":"https://example.org/?token=volatile"}]}).encode()
            self.assertIn("--write-subs", argv)
            self.assertEqual(argv[argv.index("--sub-langs")+1], "en-US")
            directory = Path(argv[argv.index("--output")+1]).parent
            (directory / (VIDEO + ".en-US.vtt")).write_bytes(VTT)
            return b""
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.transcripts.require"), patch("docsrc.acquisition.transcripts.bounded_stdout", side_effect=command):
                first = acquire(lib, LOCAL_OWNER, self.command("first", locator="https://youtu.be/"+VIDEO))
                other = acquire(lib, LOCAL_OWNER, self.command("alias", locator=URL, language="en"))
                self.assertEqual(first.document_id, other.document_id)
                self.assertEqual(first.version_id, other.version_id)
                self.assertEqual(other.status, "duplicate")
                self.assertEqual(len(calls), 2)
                refreshed = acquire(lib, LOCAL_OWNER, self.command("refresh", locator=URL, reprocess=True))
                self.assertEqual(refreshed.version_id, first.version_id)
                self.assertEqual(len(calls), 4)
                override = acquire(lib, LOCAL_OWNER, self.command("large-caption-first", locator=URL,
                    youtube_audio_fallback=True, large_media_override=True))
                self.assertEqual(override.version_id, first.version_id)
                self.assertEqual(len(calls), 6)
            row = lib.list(LOCAL_OWNER)[0]
            self.assertEqual((row["namespace"], row["external_id"], row["coverage"]), ("youtube_video", VIDEO, "transcript"))
            self.assertEqual(row["metadata"]["title"], "Fixture lecture")
            self.assertEqual(row["metadata"]["authors"], ["Fixture Channel"])
            self.assertEqual(row["metadata"]["published_at"], "2024-01-02")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.document_id, first.version_id, "caption", "creator.vtt"), VTT)
            info = self.info(lib, first, "caption-info.json")
            self.assertEqual(info["language"], "en-US")
            self.assertEqual(info["declared_language"], "en")
            self.assertEqual(info["track_kind"], "creator")
            self.assertNotIn("token", json.dumps(info))
            note = lib.read_markdown(LOCAL_OWNER, first.document_id).decode()
            self.assertIn("We will begin today", note)
            self.assertIn("00:00:01.000", note)
            self.assertIn(sha256(VTT)+".vtt", note)
            self.assertNotIn("docsrc-asset:", note)

    def test_cookie_file_is_opt_in_private_bounded_and_youtube_only(self):
        request = AcquisitionRequest(locator=URL, youtube_completed_only=True)
        file = self.root / "cookies.txt"
        valid = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture-secret\n"
        file.write_bytes(valid)
        file.chmod(0o600)
        with patch.dict(os.environ, {"DOCSRC_YOUTUBE_COOKIES_FILE": str(file)}), patch(
                "docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout") as native:
            for bad in (b"invalid", valid.replace(b".youtube.com",b".example.com"),
                        valid.replace(b".youtube.com",b"youtube.com.example.com"),
                        b"# Netscape HTTP Cookie File\n", valid + b"x" * (1024*1024)):
                file.write_bytes(bad)
                with self.assertRaisesRegex(media_native.YouTubeAcquisitionError, "Invalid local YouTube cookie file") as cm:
                    transcripts.youtube(request)
                self.assertTrue(cm.exception.authentication_required)
                self.assertNotIn(str(file),str(cm.exception))
                self.assertNotIn("fixture-secret",str(cm.exception))
            file.write_bytes(valid)
            file.chmod(0o644)
            with self.assertRaisesRegex(media_native.YouTubeAcquisitionError,"Invalid local YouTube cookie file"):
                transcripts.youtube(request)
            file.chmod(0o600)
            symlink=self.root/"linked-cookie"
            symlink.symlink_to(file)
            with patch.dict(os.environ, {"DOCSRC_YOUTUBE_COOKIES_FILE":str(symlink)}):
                with self.assertRaisesRegex(media_native.YouTubeAcquisitionError,"Invalid local YouTube cookie file"):
                    transcripts.youtube(request)
            native.assert_not_called()
            # Manual captures never consume this connector credential.
            def public(argv,**kwargs):
                self.assertIn("--no-cookies",argv)
                self.assertNotIn("--cookies",argv)
                return json.dumps({"id":VIDEO,"subtitles":{}}).encode()
            native.side_effect=public
            with self.assertRaises(media_native.NoCaptionTrack):
                transcripts.youtube(AcquisitionRequest(locator=URL))

    def test_default_youtube_cookie_file_and_disabled_lookup(self):
        state=self.root/"other-selected-state"
        path=state/"cookies"/"youtube.com"
        state.mkdir(mode=0o700)
        path.parent.mkdir(mode=0o700)
        path.mkdir(mode=0o700)
        scratch=self.root/"cookie-scratch"
        scratch.mkdir(mode=0o700)
        with patch.dict(os.environ,{"DOCSRC_INSTALLATION":str(self.root/"wrong")}):
            os.environ.pop("DOCSRC_YOUTUBE_COOKIES_FILE",None)
            self.assertIsNone(transcripts._youtube_cookie_copy(scratch,installation_state=state))
            cookie=path/"youtube.com.cookie"
            data=b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture-secret\n"
            cookie.write_bytes(data)
            cookie.chmod(0o600)
            result=transcripts._youtube_cookie_copy(scratch,installation_state=state)
            self.assertEqual(result.read_bytes(),data)
            self.assertNotEqual(result,cookie)
            result.unlink()
            with patch.dict(os.environ,{"DOCSRC_YOUTUBE_COOKIES_FILE":""}):
                self.assertIsNone(transcripts._youtube_cookie_copy(scratch,installation_state=state))
            cookie.chmod(0o644)
            with self.assertRaises(media_native.YouTubeAcquisitionError):
                transcripts._youtube_cookie_copy(scratch,installation_state=state)
            cookie.chmod(0o600)
            with patch.dict(os.environ,{"DOCSRC_YOUTUBE_COOKIES_FILE":str(state/"missing.cookie")}):
                with self.assertRaises(media_native.YouTubeAcquisitionError):
                    transcripts._youtube_cookie_copy(scratch,installation_state=state)

    def test_authenticated_caption_request_rejects_nonpublic_upload(self):
        file=self.root/"cookies.txt"
        file.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture-secret\n")
        file.chmod(0o600)
        with patch.dict(os.environ, {"DOCSRC_YOUTUBE_COOKIES_FILE":str(file)}), patch(
                "docsrc.acquisition.transcripts.require"), patch(
                "docsrc.acquisition.transcripts.bounded_stdout",return_value=json.dumps({
                    "id":VIDEO,"live_status":"was_live","availability":"private","subtitles":{"en":[]}}).encode()) as native:
            with self.assertRaisesRegex(media_native.YouTubeAcquisitionError,"confirmed public") as cm:
                transcripts.youtube(AcquisitionRequest(locator=URL,youtube_completed_only=True))
            self.assertTrue(cm.exception.item_unavailable)
            self.assertEqual(native.call_count,1)

    def test_automatic_caption_and_no_audio_fallback(self):
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            if "--dump-single-json" in argv:
                return json.dumps({"id":VIDEO, "subtitles":{"fr":[]}, "automatic_captions":{"en-orig":[]}}).encode()
            self.assertIn("--write-auto-subs", argv)
            self.assertNotIn("--write-subs", argv)
            (Path(argv[argv.index("--output")+1]).parent / (VIDEO+".en-orig.vtt")).write_bytes(VTT)
            return b""
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.transcripts.require"), patch("docsrc.acquisition.transcripts.bounded_stdout", side_effect=command):
                saved = acquire(lib, LOCAL_OWNER, self.command("auto", locator=URL))
                self.assertEqual(self.info(lib, saved, "caption-info.json")["track_kind"], "automatic")
            with patch("docsrc.acquisition.transcripts.require"), patch("docsrc.acquisition.transcripts.bounded_stdout", return_value=json.dumps({"id":VIDEO}).encode()) as native:
                with self.assertRaisesRegex(media_native.NoCaptionTrack, "audio was not downloaded"):
                    acquire(lib, LOCAL_OWNER, self.command("missing", locator=URL, language="fr"))
                native.assert_called_once()
            with patch("docsrc.acquisition.transcripts.require"), patch("docsrc.acquisition.transcripts.bounded_stdout", return_value=b'{"id":"xxxxxxxxxxx"}') as native:
                with self.assertRaisesRegex(ValueError, "identity"):
                    acquire(lib, LOCAL_OWNER, self.command("wrong", locator=URL, reprocess=True))
                native.assert_called_once()
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 1)

    def test_supplied_caption_uses_no_network_and_binds_request(self):
        supplied = Artifact("caption", "creator.vtt", "text/vtt", VTT)
        automatic = Artifact("caption", "automatic.vtt", "text/vtt", VTT.replace(b"Next point", b"Other point"))
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.transcripts.bounded_stdout", side_effect=AssertionError("must not retrieve")):
            lib = Library(i, db)
            command = self.command("supplied", locator=URL, language="en", evidence=(supplied, automatic))
            saved = acquire(lib, LOCAL_OWNER, command)
            self.assertEqual(acquire(lib, LOCAL_OWNER, command), saved)
            self.assertEqual(self.info(lib, saved, "caption-info.json")["origin"], "supplied")
            self.assertEqual(self.info(lib, saved, "caption-info.json")["selected_caption"], "creator.vtt")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, saved.document_id, saved.version_id, "caption", "automatic.vtt"), automatic.data)
            changed = replace(command, input=replace(command.input, evidence=(automatic,)))
            with self.assertRaises(Conflict):
                acquire(lib, LOCAL_OWNER, changed)
            with self.assertRaises(ValueError):
                acquire(lib, LOCAL_OWNER, self.command("wrong-language", locator=URL, language="fr", evidence=(supplied,)))
            with self.assertRaises(ValueError):
                acquire(lib, LOCAL_OWNER, self.command("unbound-language", locator=URL, evidence=(supplied,)))

    def test_supplied_caption_cli(self):
        path = self.root / "supplied.vtt"
        path.write_bytes(VTT)
        result = subprocess.run([sys.executable, "-m", "docsrc", "--installation", str(self.state),
                                 "add", URL, "--caption-file", str(path), "--caption-kind", "creator",
                                 "--language", "en", "--request-id", "cli-caption"], capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open_installation(self.state) as (i, db):
            row = Library(i, db).list(LOCAL_OWNER)[0]
            self.assertEqual(row["external_id"], VIDEO)

    @unittest.skipUnless(MEDIA_TOOLS, "FFmpeg not installed")
    def test_youtube_audio_fallback_keeps_audio_and_replays_without_retrieval(self):
        source = self.root / "audio.wav"
        source.write_bytes(wav_bytes())
        audio = self.root / "fixture.m4a"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-c:a", "aac", str(audio)], check=True)
        raw = audio.read_bytes()
        native_calls = []
        whisper_calls = []
        transcribe = self.mock_whisper(whisper_calls)
        def command(argv, **kwargs):
            if argv[0] != "yt-dlp":
                return transcribe(argv, **kwargs)
            native_calls.append(argv)
            if "--dump-single-json" in argv:
                return json.dumps({"id": VIDEO, "title": "Fixture video", "channel": "Fixture Channel",
                                   "duration": 90*60}).encode()
            self.assertNotIn("--skip-download", argv)
            self.assertIn("bestaudio", argv[argv.index("--format")+1])
            self.assertEqual(int(argv[argv.index("--max-filesize")+1]), 72*1024**2)
            self.assertEqual(argv[-1], URL)
            directory = Path(argv[argv.index("--output")+1]).parent
            (directory / (VIDEO + ".m4a")).write_bytes(raw)
            return b""
        with (open_installation(self.state) as (i, db), patch("docsrc.acquisition.transcripts.require"),
              patch("docsrc.acquisition.transcripts.bounded_stdout", side_effect=command),
              patch.dict(os.environ, {"DOCSRC_MAX_MANUAL_MEDIA_MIB":"64","DOCSRC_MAX_MANUAL_AUDIO_MINUTES":"120"})):
            os.environ.pop("DOCSRC_MAX_ARTIFACT_MIB",None)
            os.environ.pop("DOCSRC_MAX_PACKET_MIB",None)
            lib = Library(i, db)
            from docsrc.core.manual_media import ManualMedia
            ManualMedia(media_mib=80,audio_minutes=95).save()
            request = self.command("audio-fallback", locator=URL, youtube_audio_fallback=True, large_media_override=True)
            result = acquire(lib, LOCAL_OWNER, request)
            self.assertEqual(acquire(lib, LOCAL_OWNER, request), result)
            duplicate = acquire(lib, LOCAL_OWNER, self.command("audio-fallback-again", locator=URL,
                                                               youtube_audio_fallback=True, large_media_override=True))
            self.assertEqual(result.version_id, duplicate.version_id)
            self.assertEqual(len(native_calls), 2)
            self.assertEqual(len(whisper_calls), 1)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, result.document_id, result.version_id,
                                              "original", VIDEO+".m4a"), raw)
            self.assertIn(b"Audio-only stream transcribed locally", lib.read_markdown(LOCAL_OWNER, result.document_id))

    @unittest.skipUnless(MEDIA_TOOLS, "FFmpeg not installed")
    def test_caption_429_transcribes_audio_or_opted_in_combined_video(self):
        wav = self.root / "voice.wav"
        wav.write_bytes(wav_bytes())
        for large, ext in ((False, "m4a"), (True, "mp4")):
            source = self.root / ("fixture." + ext)
            video = ["-f", "lavfi", "-i", "color=s=32x32:d=1"] if large else []
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *video, "-i", str(wav),
                            "-t", "1", "-c:a", "aac", str(source)], check=True)
            calls, phases = [], []
            transcribe = self.mock_whisper(calls)

            def command(argv, **kwargs):
                if argv[0] != "yt-dlp":
                    return transcribe(argv, **kwargs)
                self.assertIn("--no-cookies", argv)
                self.assertEqual(argv[-1], URL)
                if "--dump-single-json" in argv:
                    return json.dumps({"id": VIDEO, "title": "Fixture", "automatic_captions": {"en": []},
                                       "availability": "public", "live_status": "was_live"}).encode()
                if "--write-auto-subs" in argv:
                    kwargs["stderr_path"].write_text("ERROR: HTTP Error 429: Too Many Requests (private-token)")
                    raise NativeProcessError("yt-dlp", 1)
                selector = argv[argv.index("--format") + 1]
                self.assertTrue(selector.startswith("bestaudio"))
                self.assertEqual("/best[ext=mp4]" in selector, large)
                self.assertEqual(int(argv[argv.index("--max-filesize")+1]), kwargs["file_budget"])
                (kwargs["cwd"] / f"{VIDEO}.{ext}").write_bytes(source.read_bytes())
                return b""

            with (self.subTest(large=large), open_installation(self.state) as (installation, db),
                  patch.object(transcripts, "require"), patch.object(transcripts, "bounded_stdout", side_effect=command),
                  patch.object(transcripts, "report", side_effect=phases.append)):
                lib = Library(installation, db)
                receipt = acquire(lib, LOCAL_OWNER, self.command("limited-" + ext, locator=URL,
                    youtube_audio_fallback=True, large_media_override=large))
                info = self.info(lib, receipt, "youtube-audio-info.json")
                self.assertEqual(info["reason"], "caption_download_failed")
                self.assertEqual(info["video_sha256" if large else "audio_sha256"], sha256(source.read_bytes()))
                self.assertEqual(lib.read_artifact(LOCAL_OWNER, receipt.document_id, receipt.version_id,
                                                  "original", f"{VIDEO}.{ext}"), source.read_bytes())
                note = lib.read_markdown(LOCAL_OWNER, receipt.document_id)
                self.assertIn(b"caption download failed (HTTP 429)", note)
                self.assertIn(b"Local fixture speech", note)
                self.assertNotIn(b"private-token", note)
                self.assertEqual(len(calls), 1)
                self.assertEqual(phases, ["captions", "caption_warning", "media", "preparing_audio", "transcribing"])

    def test_caption_fallback_only_retries_eligible_transfer_failures(self):
        request = AcquisitionRequest(locator=URL, youtube_audio_fallback=True)
        limited = "ERROR: HTTP Error 429: Too Many Requests (private-token)"
        def command(argv, **kwargs):
            if "--dump-single-json" in argv and case != "metadata":
                return json.dumps({"id": VIDEO, "subtitles": {"en": []}, "live_status": "not_live",
                                   "availability": "private" if case == "private" else "public"}).encode()
            if case == "timeout":
                raise TimeoutError()
            if case == "limit":
                raise NativeOutputLimit("scratch", 1024)
            if case == "wrong-file":
                (kwargs["cwd"] / "wrong.vtt").write_bytes(VTT)
                return b""
            if case == "missing":
                return b""
            if case == "empty":
                (kwargs["cwd"] / f"{VIDEO}.en.vtt").write_bytes(b"")
                return b""
            kwargs["stderr_path"].write_text({
                "auth": limited + "\nERROR: Sign in to confirm you're not a bot",
                "removed": "ERROR: This video has been removed",
                "options": "ERROR: no such option",
                "warning": "WARNING: HTTP Error 429: Too Many Requests",
                "transfer": "ERROR: Unable to download video subtitles for 'en'",
            }.get(case, limited))
            if case == "warning":
                return b""
            raise NativeProcessError("yt-dlp", 1)

        with (patch.object(transcripts, "require"), patch.object(transcripts, "bounded_stdout", side_effect=command),
              patch.object(transcripts, "_youtube_audio") as audio):
            for case in ("metadata", "auth", "removed", "private", "options", "limit", "wrong-file",
                         "captions-only", "connector"):
                with self.subTest(case=case):
                    capture = (replace(request, youtube_audio_fallback=False, youtube_completed_only=case=="connector")
                               if case in ("captions-only", "connector") else request)
                    with self.assertRaises((media_native.YouTubeAcquisitionError, ValueError)) as error:
                        transcripts.youtube(capture)
                    self.assertNotIn("private-token", str(error.exception))
                    audio.assert_not_called()
            for case in ("timeout", "warning", "transfer", "missing", "empty"):
                with self.subTest(case=case):
                    self.assertIs(transcripts.youtube(request), audio.return_value)
                    audio.assert_called_once()
                    audio.reset_mock()

    def test_caption_429_reports_the_actual_fallback_failure_without_native_output(self):
        request = AcquisitionRequest(locator=URL, youtube_audio_fallback=True)
        media_error = "ERROR: Transfer failed (private-token)"
        def command(argv, **kwargs):
            if "--dump-single-json" in argv:
                return json.dumps({"id": VIDEO, "subtitles": {"en": []}, "duration": duration}).encode()
            if "--write-subs" in argv:
                kwargs["stderr_path"].write_text("ERROR: HTTP Error 429: Too Many Requests (private-token)")
            else:
                kwargs["stderr_path"].write_text(media_error)
            raise NativeProcessError("yt-dlp", 1, b"private-token")

        with (patch.object(transcripts, "require"), patch.object(transcripts, "bounded_stdout", side_effect=command),
              patch.object(transcripts, "local_model") as model):
            duration = 3700
            with self.assertRaisesRegex(media_native.YouTubeAcquisitionError, "HTTP 429.*60-minute.*Allow larger media"):
                transcripts.youtube(request)
            model.assert_not_called()
            duration = 100
            model.side_effect = CoreError("private-token")
            with self.assertRaisesRegex(media_native.YouTubeAcquisitionError, "HTTP 429.*Whisper model") as error:
                transcripts.youtube(request)
            self.assertNotIn("private-token", str(error.exception))
            model.side_effect = None
            with self.assertRaisesRegex(media_native.YouTubeAcquisitionError, "HTTP 429.*media download failed") as error:
                transcripts.youtube(request)
            self.assertNotIn("private-token", str(error.exception))
            media_error = "ERROR: Requested format is not available. (private-token)"
            with self.assertRaisesRegex(media_native.YouTubeAcquisitionError, "HTTP 429.*25 MiB.*Allow larger media") as error:
                transcripts.youtube(request)
            self.assertNotIn("private-token", str(error.exception))

    def test_default_model_download_is_consent_gated_and_reusable(self):
        from docsrc.acquisition import model_download
        cache = self.root / "private-models" / "default"
        def fake_download(folder):
            (folder / "config.json").write_text('{"model_type":"whisper"}')
            (folder / "weights.safetensors").write_bytes(b"fixture")
        with patch.dict(os.environ, {"DOCSRC_WHISPER_MODEL": "", "DOCSRC_WHISPER_MODEL_ID": ""}), \
             patch.object(model_download, "default_model_path", return_value=cache), \
             patch.object(model_download, "WEIGHT_BYTES", 1), \
             patch.object(model_download, "_download_model", side_effect=fake_download) as download:
            with self.assertRaisesRegex(CoreError, "model not installed"):
                transcripts.local_model()
            download.assert_not_called()
            with model_download.model_download_consent(lambda: False):
                with self.assertRaises(CoreError):
                    transcripts.local_model()
            download.assert_not_called()
            with model_download.model_download_consent(lambda: True):
                first = transcripts.local_model()
            self.assertEqual(first.name, model_download.DEFAULT_MODEL)
            self.assertEqual(transcripts.local_model(), first)
            download.assert_called_once()

    def test_local_transcription_requires_explicit_profile_and_configured_model(self):
        asset = Artifact("original", "recording.wav", "audio/wav", wav_bytes())
        with open_installation(self.state) as (i, db):
            lib = Library(i, db)
            with patch("docsrc.acquisition.transcripts.bounded_stdout", side_effect=AssertionError("must not transcribe")):
                with self.assertRaisesRegex(CoreError, "explicit --profile"):
                    acquire(lib, LOCAL_OWNER, self.command("auto", file=asset))
                with patch.dict(os.environ, {"DOCSRC_WHISPER_MODEL":"mlx-community/whisper-large-v3-turbo"}):
                    with self.assertRaisesRegex(CoreError, "absolute local directory"):
                        acquire(lib, LOCAL_OWNER, self.command("remote-model", file=asset, profile="audio"))
                with self.assertRaisesRegex(CoreError, "not configured"):
                    acquire(lib, LOCAL_OWNER, self.command("wrong-model", file=asset, profile="audio", transcription_model="not-installed"))
            self.assertEqual(lib.list(LOCAL_OWNER), [])

    def mock_whisper(self, calls, raw=TRANSCRIPT):
        def command(argv, **kwargs):
            if argv[0] != "mlx_whisper":
                return bounded_stdout(argv, **kwargs)
            calls.append(argv)
            self.assertEqual(argv[argv.index("--model")+1], str(self.model))
            self.assertEqual(kwargs["env"]["HF_HUB_OFFLINE"], "1")
            self.assertEqual(kwargs["env"]["TRANSFORMERS_OFFLINE"], "1")
            self.assertEqual(argv[argv.index("--output-format")+1], "json")
            with wave.open(argv[1], "rb") as audio:
                self.assertEqual(audio.getnchannels(), 1)
                self.assertEqual(audio.getframerate(), 16000)
            output = Path(argv[argv.index("--output-dir")+1]) / "transcript.json"
            if raw is not None:
                output.write_bytes(raw)
            return b""
        return command

    @unittest.skipUnless(MEDIA_TOOLS, "FFmpeg not installed")
    def test_real_audio_decode_original_whisper_options_and_replay(self):
        data = wav_bytes()
        asset = Artifact("original", "recording.wav", "audio/wav", data)
        calls = []
        command = self.command("audio", file=asset, profile="audio")
        from docsrc.acquisition.native_io import require
        def required(name, hint):
            if name != "mlx_whisper":
                require(name, hint)
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.transcripts.require", side_effect=required), patch("docsrc.acquisition.transcripts.bounded_stdout", side_effect=self.mock_whisper(calls)):
            lib = Library(i, db)
            first = acquire(lib, LOCAL_OWNER, command)
            self.assertEqual(calls[0][calls[0].index("--condition-on-previous-text")+1], "False")
            self.assertNotIn("--language", calls[0])
            renamed = acquire(lib, LOCAL_OWNER, self.command("renamed", file=replace(asset, name="copy.wav"), profile="audio"))
            self.assertEqual(renamed.version_id, first.version_id)
            self.assertEqual(len(calls), 1)
            explicit = acquire(lib, LOCAL_OWNER, self.command("options", file=asset, profile="audio",
                                                            language="English", continuous_context=True,
                                                            transcription_model="fixture-whisper"))
            self.assertNotEqual(explicit.version_id, first.version_id)
            self.assertEqual(explicit.document_id, first.document_id)
            self.assertEqual(calls[1][calls[1].index("--language")+1], "English")
            self.assertEqual(calls[1][calls[1].index("--condition-on-previous-text")+1], "True")
            info = self.info(lib, explicit, "transcript-info.json")
            self.assertEqual(info["detected_language"], "en")
            self.assertEqual(info["segments"], 1)
            self.assertAlmostEqual(info["decoded_duration_seconds"], 1)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.document_id, first.version_id, "original", "recording.wav"), data)
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, first.document_id, first.version_id, "transcript", "transcript.json"), TRANSCRIPT)
            self.assertIn(b"Local fixture speech", lib.read_markdown(LOCAL_OWNER, explicit.document_id))
            # Model revision is bound to actual weights, not just a user label.
            (self.model / "model.safetensors").write_bytes(b"changed synthetic weights")
            changed = acquire(lib, LOCAL_OWNER, self.command("new-model", file=asset, profile="audio"))
            self.assertNotEqual(changed.version_id, first.version_id)
            self.assertEqual(len(calls), 3)
            # Exact completed request replay doesn't require an installed model.
            with patch.dict(os.environ, {"DOCSRC_WHISPER_MODEL": ""}):
                replay = acquire(lib, LOCAL_OWNER, command)
                self.assertEqual(replay.version_id, first.version_id)
            self.assertEqual(len(lib.list(LOCAL_OWNER)), 1)

    @unittest.skipUnless(MEDIA_TOOLS, "FFmpeg not installed")
    def test_real_video_audio_track_and_missing_audio(self):
        audio = self.root / "fixture.wav"
        audio.write_bytes(wav_bytes())
        video = self.root / "fixture.mp4"
        silent = self.root / "silent.mp4"
        common = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                  "color=c=black:s=32x32:r=10:d=1"]
        subprocess.run([*common, "-i", str(audio), "-t", "1", "-c:v", "mpeg4", "-c:a", "aac", "-y", str(video)], check=True, capture_output=True)
        subprocess.run([*common, "-t", "1", "-c:v", "mpeg4", "-an", "-y", str(silent)], check=True, capture_output=True)
        calls = []
        from docsrc.acquisition.native_io import require
        def required(name, hint):
            if name != "mlx_whisper":
                require(name, hint)
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.transcripts.require", side_effect=required), patch("docsrc.acquisition.transcripts.bounded_stdout", side_effect=self.mock_whisper(calls)):
            lib = Library(i, db)
            data = video.read_bytes()
            asset = Artifact("original", "fixture.mp4", "video/mp4", data)
            saved = acquire(lib, LOCAL_OWNER, self.command("video", file=asset, profile="video"))
            self.assertIn(b"No visual analysis", lib.read_markdown(LOCAL_OWNER, saved.document_id))
            self.assertEqual(lib.read_artifact(LOCAL_OWNER, saved.document_id, saved.version_id, "original", "fixture.mp4"), data)
            audio_result = acquire(lib, LOCAL_OWNER, self.command("audio-track", file=asset, profile="audio"))
            self.assertEqual(audio_result.document_id, saved.document_id)
            self.assertEqual(self.info(lib, audio_result, "transcript-info.json")["source_profile"], "audio")
            with self.assertRaisesRegex(CoreError, "no audio track"):
                acquire(lib, LOCAL_OWNER, self.command("silent", file=Artifact("original", "silent.mp4", "video/mp4", silent.read_bytes()), profile="video"))
            self.assertEqual(len(calls), 2)
            # A replay is temporary. Exercise the real FFprobe/FFmpeg path,
            # and retain transcript bytes without an orphaned original link.
            from docsrc.acquisition.tweet_captions import retrieve, TweetVideoUnavailable
            from test_tweet_broadcast import POST, URL as post_url, INFO, BID
            def replay(argv, **kwargs):
                if "--dump-single-json" in argv:
                    return json.dumps(INFO)
                (kwargs["cwd"] / (BID+".mp4")).write_bytes(data)
                return b""
            with (patch("docsrc.acquisition.tweet_broadcast.require"),
                  patch("docsrc.acquisition.tweet_captions.fetch",return_value=b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nstream.m3u8")):
                def capture():
                    return retrieve(POST,post_url,"en",runner=replay,downloaded_videos={},require_video=True)
                text,assets=capture()
                self.assertIn("Local fixture speech",text)
                self.assertNotIn(asset.digest,text)
                self.assertTrue(any(a.role=="transcript" for a in assets))
                data=silent.read_bytes()
                with self.assertRaisesRegex(TweetVideoUnavailable,"downloaded temporarily.*no audio track") as failure:
                    capture()
                self.assertNotIn("Retry with Allow",str(failure.exception))
                with patch.dict(os.environ,{"DOCSRC_WHISPER_MODEL":str(self.root/"private-missing")}):
                    with self.assertRaisesRegex(TweetVideoUnavailable,"Whisper model unavailable") as failure:
                        capture()
                    self.assertNotIn("private-missing",str(failure.exception))

    @unittest.skipUnless(MEDIA_TOOLS, "FFmpeg not installed")
    def test_no_success_for_invalid_media_or_missing_transcript(self):
        from docsrc.acquisition.native_io import require
        def required(name, hint):
            if name != "mlx_whisper":
                require(name, hint)
        calls = []
        with open_installation(self.state) as (i, db), patch("docsrc.acquisition.transcripts.require", side_effect=required), patch("docsrc.acquisition.transcripts.bounded_stdout", side_effect=self.mock_whisper(calls, raw=None)):
            lib = Library(i, db)
            invalid = Artifact("original", "playlist.wav", "audio/wav", b"#EXTM3U\nfile:///etc/passwd\n")
            with self.assertRaises(CoreError):
                acquire(lib, LOCAL_OWNER, self.command("invalid", file=invalid, profile="audio"))
            self.assertEqual(calls, [])
            valid = Artifact("original", "recording.wav", "audio/wav", wav_bytes())
            with self.assertRaisesRegex(CoreError, "did not produce"):
                acquire(lib, LOCAL_OWNER, self.command("no-output", file=valid, profile="audio"))
            self.assertEqual(len(calls), 1)
            self.assertEqual(lib.list(LOCAL_OWNER), [])

    def test_timestamp_warnings_and_structural_failures(self):
        result = json.loads(TRANSCRIPT)
        result["segments"].append({"start":0.5,"end":30.0,"text":"speech"})
        result["segments"].append({"start":0.2,"end":0.7,"text":"speech"})
        text, _, count, warning = transcripts._transcript_result(json.dumps(result).encode(), 1)
        self.assertEqual((text,count),("Local fixture speech.",3))
        self.assertIn("segment 2 of 3 ends at 30.000s", warning)
        self.assertIn("2 affected", warning)
        with self.assertRaisesRegex(CoreError, "line 1, column"):
            transcripts._transcript_result(b'{"text":', 1)
        for start in (None, True, "private", float("nan")):
            result["segments"][1]["start"]=start
            with self.assertRaisesRegex(CoreError, "segment 2.*start") as caught:
                transcripts._transcript_result(json.dumps(result).encode(),1)
            self.assertNotIn("private",str(caught.exception))

    @unittest.skipUnless(MEDIA_TOOLS, "FFmpeg not installed")
    def test_replay_diagnostics_survive_restart(self):
        from uuid import uuid4
        from docsrc.server.capture import submit, CaptureConflict
        from docsrc.acquisition.tweet_captions import retrieve
        from docsrc.core.status import operations
        from docsrc.core.capture_diagnostics import recent
        from test_tweet_broadcast import POST, URL as post_url, INFO, BID
        from docsrc.acquisition.native_io import require

        def runner(argv, **kwargs):
            if "--dump-single-json" in argv:
                return json.dumps(INFO)
            (kwargs["cwd"] / (BID+".mp4")).write_bytes(video.read_bytes())
            return b""

        def capture(raw):
            item={"item_id":"1","locator":post_url,"profile_hint":"tweet","capture_intent":"link_only",
                  "acquisition_policy":"server_if_allowed","tweet_caption_language":"en",
                  "large_media_override":True,"metadata":{"tweet_media":"all"}}
            envelope={"schema_version":2,"capture_id":str(uuid4()),"source_channel":"firefox",
                      "sensitivity":"public","items":[item]}
            with patch("docsrc.acquisition.transcripts.bounded_stdout",side_effect=self.mock_whisper([],raw)):
                return submit(lib,LOCAL_OWNER,json.dumps(envelope).encode())

        video=self.root/"recording.mp4"
        audio=self.root/"voice.wav"
        audio.write_bytes(wav_bytes())
        subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","color=s=32x32:d=1",
                        "-i",str(audio),"-t","1","-c:v","mpeg4","-c:a","aac",str(video)],check=True)
        padded=TRANSCRIPT.replace(b"0.75",b"29.98")
        with (open_installation(self.state) as (installation,db),
              patch("docsrc.acquisition.tweet.live_http",return_value=json.dumps({"code":200,"status":POST,"thread":[POST]}).encode()),
              patch("docsrc.acquisition.tweet_broadcast.require"),
              patch("docsrc.acquisition.transcripts.require",side_effect=lambda n,h:None if n=="mlx_whisper" else require(n,h)),
              patch("docsrc.acquisition.tweet_captions.fetch",return_value=b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nstream.m3u8"),
              patch("docsrc.acquisition.tweet_captions.retrieve",side_effect=lambda *a,**kw:retrieve(*a,runner=runner,**kw))):
            lib=Library(installation,db)
            with self.assertRaisesRegex(CaptureConflict,"segment 1.*end time"):
                capture(TRANSCRIPT.replace(b"0.75",b'"secret"'))
            self.assertFalse(lib.list(LOCAL_OWNER))
            receipt=capture(padded)
            self.assertEqual(receipt["items"][0]["video_results"][0]["captions"],["transcribed","timing_warning"])
            doc,=lib.list(LOCAL_OWNER)
            markdown=lib.read_markdown(LOCAL_OWNER,doc["document_id"])
            self.assertIn(b"Local fixture speech.",markdown)
            self.assertIn(b"Timing warning",markdown)
            version=db.execute("SELECT id FROM versions").fetchone()[0]
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,doc["document_id"],version,"transcript","x-video-1-transcript.json"),padded)
        with open_installation(self.state) as (installation,db):
            issues=operations(Library(installation,db),LOCAL_OWNER)["operations"]["capture_diagnostics"]
            self.assertEqual([i["outcome"] for i in issues],["Warning","Rejected"])
            self.assertIn("29.980s",issues[0]["detail"])
            self.assertIn("segment 1",issues[1]["detail"])
            self.assertNotIn("secret",str(issues))
            self.assertNotIn("fixture speech",str(issues))
            self.assertNotIn(str(self.root),str(issues))
            self.assertEqual(recent(self.state,"elsewhere"),[])

    def test_native_scratch_output_budget(self):
        directory = self.root / "scratch"
        directory.mkdir()
        with self.assertRaisesRegex(CoreError, "scratch output exceeds"):
            bounded_stdout([sys.executable, "-c", "from pathlib import Path; Path('large').write_bytes(b'x'*4096)"],
                           cwd=directory, watch_directory=directory, file_budget=1024)


if __name__ == "__main__":
    unittest.main()
