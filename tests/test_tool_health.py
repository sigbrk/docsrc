"""Offline service tool checks and bounded diagnostics."""
import os
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path

from docsrc.server import tool_health as health


class ToolHealthTest(TestCase):
    def test_inventory_and_ocr_alternatives(self):
        self.assertEqual(set(health.TOOLS_SETUP),set(health.TOOLS))
        with (patch.dict(os.environ,{"DOCSRC_WHISPER_MODEL":"/missing/synthetic-model"}),
              patch.object(health.shutil,"which",return_value=None),
              patch.object(health,"bounded_stdout") as run):
            result=health.check_tools(Event())
            tools={i["tool"] for i in result["issues"]}
            self.assertTrue({"ffmpeg","ffprobe","mlx_whisper","Whisper model","tesseract"} <= tools)
            self.assertNotIn("mac-ocr",tools)
            self.assertNotIn("/missing",str(result))
            run.assert_not_called()

    def test_no_download_and_broken_startup(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ,{"DOCSRC_WHISPER_MODEL":folder}):
            model=Path(folder)
            (model/"config.json").write_text('{"model_type":"whisper"}')
            (model/"weights.npz").write_bytes(b"synthetic")
            health.check_model_files()
            with (patch.object(health.shutil,"which",return_value="/private/bin"),
                  patch.object(health,"bounded_stdout") as run):
                run.side_effect=health.NativeProcessError("ffmpeg",2,b"sensitive")
                self.assertEqual(health.probe("ffmpeg",Event()),"Startup failed (exit 2)")
                run.side_effect=TimeoutError()
                self.assertIn("timed out",health.probe("ffprobe",Event()))
                run.side_effect=None
                run.return_value=b"old"
                self.assertIn("required",health.probe("mlx_whisper",Event()))
                run.return_value=b"--condition-on-previous-text --output-name --output-format"
                self.assertIsNone(health.probe("mlx_whisper",Event()))

    def test_invalid_timeout(self):
        with patch.dict(os.environ, {"DOCSRC_TOOL_CHECK_TIMEOUT":"0"}):
            with self.assertRaisesRegex(ValueError, "DOCSRC_TOOL_CHECK_TIMEOUT"):
                health.ToolHealth()

    def test_cache_coalesces_and_rechecks(self):
        checks=health.ToolHealth()
        self.addCleanup(checks.close)
        ready=Event()
        def run(stop, timeout):
            ready.wait(2)
            return {"issues":[],"checked_at":"now"}
        with patch.object(health,"check_tools",side_effect=run) as check:
            self.assertTrue(checks.view()["checking"])
            self.assertTrue(checks.view(refresh=True)["checking"])
            ready.set()
            checks._pending.result(timeout=3)
            self.assertFalse(checks.view()["checking"])
            self.assertFalse(checks.view()["checking"])
            check.assert_called_once()
            self.assertTrue(checks.view(refresh=True)["checking"])
            checks._pending.result(timeout=3)
            self.assertEqual(check.call_count,2)
