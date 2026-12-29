"""Exercise slow storage through the real service dispatcher, without a provider."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from docsrc.core import delivery, file_work, filesystem, transient
from docsrc.core.collections import local_collection_actor
from docsrc.core.commands import IntegrityError, ReviewCommand
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire_steps
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact
from docsrc.core.staging import Staging
from docsrc.server.runtime import WriterDispatch
from test_delivery import command


class FileWorkTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        initialize(root/"state", root/"vault", collection="fixture")
        self.installation, self.db = self.enterContext(open_installation(root/"state"))
        self.library = Library(self.installation, self.db)
        self.actor = local_collection_actor(self.db, "fixture")
        self.stage = Staging(self.library)
        self.dispatch = WriterDispatch(self.db)
        self.addCleanup(self.dispatch.close)
        self.data = b"bytes" * (file_work.BULK // 4)

    def request(self, key, admission=AdmissionPolicy.STAGE):
        cmd = command("fixture", key, "Short observation", admission=admission)
        asset = Artifact("media", "media.mp4", "video/mp4", self.data)
        return replace(cmd, input=replace(cmd.input, assets=(asset,)))

    def pump(self, done):
        deadline = time.monotonic() + 5
        while not done():
            if time.monotonic() >= deadline:
                self.fail("writer stalled")
            if not self.dispatch.run_one():
                self.dispatch.ready.wait(.005)
                self.dispatch.ready.clear()

    def stalled(self, command, *, verify=False, during=None):
        """Block actual byte transfers. Every metadata write must still run."""
        entered, release = Event(), Event()
        original = file_work._prove if verify else file_work._write_copy
        owner = get_ident()

        def pause(*args):
            self.assertNotEqual(owner, get_ident())
            entered.set()
            self.assertTrue(release.wait(5))
            return original(*args)

        with patch.object(file_work, "_prove" if verify else "_write_copy", pause):
            future = self.dispatch.submit(command)
            try:
                self.pump(lambda: entered.is_set() or future.done())
                if future.done():
                    self.fail(f"no file suspension for {future.result()}")
                self.assertFalse(self.db.in_transaction)

                def mutate():
                    with self.db:
                        return self.db.execute("UPDATE collections SET id=id WHERE id='fixture'").rowcount

                other = self.dispatch.submit(mutate)
                self.pump(other.done)
                self.assertEqual(other.result(), 1)
                self.assertFalse(future.done())
                if during:
                    during()
            finally:
                release.set()
            self.pump(future.done)
            return future.result()

    def test_save_and_staged_promotion(self):
        cmd = self.request("one", AdmissionPolicy.AUTO_SAVE)
        receipt = self.stalled(lambda: acquire_steps(self.library, self.actor, cmd))
        self.assertEqual(receipt.status, "saved")
        staged = self.stalled(lambda: self.stage.stage_steps(self.actor, self.request("two")))
        promote = ReviewCommand("promote", staged.candidate_id, staged.revision, "promote")
        self.stalled(lambda: self.stage.review_steps(self.actor, promote, "fixture"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM documents").fetchone()[0], 2)
        for path, in self.db.execute("SELECT path FROM artifacts WHERE role='media'"):
            self.assertEqual(self.library._path(path).read_bytes(), self.data)
        for root in (self.installation.work, self.installation.library/".docsrc"):
            self.assertFalse(list(root.glob(".docsrc-prepare-*")))

    def test_private_forward_pull_and_ack(self):
        sub = delivery.create_subscription(self.library, self.actor, "fixture", "fixture",
            "from_now", filter="all_admitted")["id"]
        candidate = self.stage.stage(self.actor, self.request("forward"))
        self.stalled(lambda: transient.review_steps(self.library, self.actor, "fixture",
            candidate.candidate_id, candidate.revision, "dispatch"))
        leased = self.stalled(lambda: delivery.pull_steps(self.library, sub), verify=True)
        event = leased["event"]
        result = self.stalled(lambda: delivery.acknowledge_steps(self.library, sub,
            event["id"], leased["lease_id"], uuid4().hex, event["event_digest"], event["manifest_digest"]),
            verify=True)
        self.assertEqual(result["status"], "acked")

    def test_staged_bytes_changed_during_forward_are_never_admitted(self):
        candidate = self.stage.stage(self.actor, self.request("edited"))
        row = self.stage._row("fixture", candidate.candidate_id)
        directory, plan = self.stage._payload(row, "prepared_payload")
        path = directory / plan["packets"][0]["assets"][0]["sha256"]
        with self.assertRaises(IntegrityError):
            self.stalled(lambda: transient.review_steps(self.library, self.actor, "fixture",
                candidate.candidate_id, candidate.revision, "forward"), during=lambda: path.write_bytes(b"changed"))
        self.assertFalse(self.db.execute("SELECT 1 FROM delivery_events").fetchone())
        self.assertEqual(self.stage._row("fixture", candidate.candidate_id)["state"], "inbox")

    def test_large_note_revision_and_confirmed_deletion(self):
        from docsrc.core import deletion, deletion_io

        original_read = filesystem.read_regular
        original_verify = deletion_io.verify_at
        owner = get_ident()

        def read(path, limit=filesystem.MAX_MANAGED_BYTES):
            if path.stat().st_size >= file_work.BULK:
                self.assertNotEqual(get_ident(), owner, "bulk file read on writer")
            return original_read(path, limit)

        def verify_at(fd, name, digest, size, **options):
            if size >= file_work.BULK and get_ident() != owner:
                checked.append(name)
            return original_verify(fd, name, digest, size, **options)

        checked = []
        with patch.object(filesystem, "read_regular", read), patch.object(deletion_io, "verify_at", verify_at):
            for revision in ("a", "b"):
                cmd = command("fixture", "long", revision * file_work.BULK, request=revision)
                receipt = self.stalled(lambda: acquire_steps(self.library, self.actor, cmd))
            plan = deletion.plan_delete(self.library, self.actor, receipt.document_id, "fixture")
            checked.clear()
            future = self.dispatch.submit(lambda: deletion.delete_steps(self.library, self.actor,
                receipt.document_id, plan["digest"], "fixture"))
            self.pump(future.done)
            self.assertEqual(future.result()["status"], "completed")
            self.assertGreaterEqual(len(checked), 8)  # originals and quarantine

    def test_restart_discards_only_unpublished_private_scratch(self):
        batch = file_work.FileWork()
        scratch = batch.directory(self.installation.work, self.installation.id)
        path = scratch / uuid4().hex
        path.write_bytes(self.data)
        unrelated = self.installation.work / "unrelated"
        unrelated.write_bytes(b"fixture")
        file_work.recover_scratch(self.installation)
        self.assertFalse(scratch.exists())
        self.assertEqual(unrelated.read_bytes(), b"fixture")
        batch.close()
