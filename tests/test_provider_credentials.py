import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docsrc.core.commands import ActionConflict
from docsrc.core.semantic_provider import key_for
from docsrc.server.provider_credentials import CredentialChange, inventory, update


class ProviderCredentialTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def save(self, provider, value, revision="missing"):
        update(self.state, CredentialChange(provider=provider, action="save",
                                            revision=revision, value=value))

    def test_model_keys_and_host_precedence(self):
        for provider, model in (("openai", "fixture"), ("openrouter", "fixture/model")):
            self.save(provider, "local-" + provider)
            name = provider + ":" + model
            self.assertEqual(key_for(name, self.state), "local-" + provider)
            with patch.dict(os.environ, {provider.upper() + "_API_KEY": "external"}):
                self.assertEqual(key_for(name, self.state), "external")
                row = next(i for i in inventory(self.state)["items"] if i["provider"] == provider)
                self.assertIn("blocked", row)
                with self.assertRaises(ActionConflict):
                    self.save(provider, "replacement")
            self.assertEqual(key_for(name, self.state), "local-" + provider)

    def test_inventory_is_read_only_and_save_refuses_directory_link(self):
        inventory(self.state)
        self.assertFalse(list(self.state.iterdir()))
        (self.state / "api-keys").symlink_to(self.state)
        with self.assertRaises(ValueError):
            self.save("openai", "fixture")
        self.assertFalse((self.state / "openai.key").exists())

    def test_cookie_status_tracks_connector_reads_without_rewriting(self):
        from docsrc.acquisition import substack, transcripts
        jar = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture\n"
        youtube = self.state / "cookies/youtube.com/youtube.com.cookie"
        shared = self.state / "cookies/substack.com/substack.com.cookie"
        (self.state / "cookies").mkdir(mode=0o700)
        for path, value in ((youtube, jar), (shared, b"substack.sid=fixture")):
            path.parent.mkdir(mode=0o700)
            path.write_bytes(value)
            path.chmod(0o600)
        def rows():
            return {item["provider"]: item for item in inventory(self.state)["items"]}
        for overrides in ({}, {substack.COOKIES_ENV: str(shared.parent),
                               transcripts.YOUTUBE_COOKIES_ENV: str(youtube)}):
            with patch.dict(os.environ, overrides):
                self.assertEqual(transcripts.youtube_cookie_snapshot(self.state)[0], jar)
                self.assertEqual(substack.session_cookie("fixture.substack.com", installation_state=self.state),
                                 "substack.sid=fixture")
                result = rows()
                for site in ("youtube", "substack"):
                    self.assertEqual(result[site]["status"], "readable")
                    self.assertEqual("blocked" in result[site], bool(overrides))
                self.assertNotIn("sid=fixture", str(result))
        os.link(shared, self.state / "second-link")
        self.assertEqual(rows()["substack"]["status"], "readable")
        self.assertIn("blocked", rows()["substack"])
        youtube.write_bytes(b"malformed")
        self.assertEqual(rows()["youtube"]["status"], "unreadable")
        youtube.unlink()
        self.assertEqual(rows()["youtube"]["status"], "file missing")

    def test_reject_mixed_cookie_export_before_overwriting(self):
        jar = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture\n"
        self.save("youtube", jar)
        row = next(i for i in inventory(self.state)["items"] if i["provider"] == "youtube")
        with self.assertRaisesRegex(ValueError, "non-YouTube"):
            self.save("youtube", jar + ".example.org\tTRUE\t/\tTRUE\t0\tSID\tother\n", row["revision"])
        self.assertEqual((self.state / "cookies/youtube.com/youtube.com.cookie").read_text(), jar)
