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

    def test_reject_mixed_cookie_export_before_overwriting(self):
        jar = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture\n"
        self.save("youtube", jar)
        row = next(i for i in inventory(self.state)["items"] if i["provider"] == "youtube")
        with self.assertRaisesRegex(ValueError, "non-YouTube"):
            self.save("youtube", jar + ".example.org\tTRUE\t/\tTRUE\t0\tSID\tother\n", row["revision"])
        self.assertEqual((self.state / "cookies/youtube.com/youtube.com.cookie").read_text(), jar)
