"""Disposable Git remotes. Only SSH transport is replaced, never Git."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core import git_backup, git_publish
from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.commands import CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.deletion import delete, plan_delete, withdraw
from docsrc.core.installation import initialize, open_installation
from docsrc.core.io_steps import run_inline
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact
from test_catalog_exports import packet


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args])


def transport(root):
    # Git invokes ssh with a single quoted git-receive-pack command.
    executable = root / "ssh"
    executable.write_text("""#!/bin/sh
for last do :; done
case "$last" in
  "git-upload-pack 'vault.git'") exec git-upload-pack "$(dirname "$0")/vault.git" ;;
  "git-upload-pack 'author.git'") exec git-upload-pack "$(dirname "$0")/author.git" ;;
  "git-receive-pack 'vault.git'") exec git-receive-pack "$(dirname "$0")/vault.git" ;;
  "git-receive-pack 'author.git'") exec git-receive-pack "$(dirname "$0")/author.git" ;;
  *) echo sensitive-transport-output >&2; exit 1 ;;
esac
""")
    executable.chmod(0o700)
    for name in ("vault", "author"):
        subprocess.check_call(["git", "init", "-q", "--bare", "-b", "main", root / (name+".git")])


class GitBackupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        transport(self.root)
        self.enterContext(patch.dict(os.environ, PATH=str(self.root)+os.pathsep+os.environ["PATH"]))
        self.state = self.root / "state"
        self.vault = self.root / "library"
        initialize(self.state, self.vault)
        installation, db = self.enterContext(open_installation(self.state))
        self.lib = Library(installation, db)
        self.jobs = git_backup.Backups()
        self.repo = self.state / "git-library.git"
        self.remote = self.root / "vault.git"
        self.author = self.root / "author.git"

    def save(self, key, author="Alice", collection="reference", published=None):
        content = packet(key, key, "Body of "+key, authors=(author,), published=published)
        return self.lib.save(local_collection_actor(self.lib.db,collection),
            IntakeRequest(key,collection,AdmissionPolicy.AUTO_SAVE,content))

    def configure(self, remote="git@backup:vault.git", author=None, collection="reference"):
        self.jobs.change(self.lib, collection if author else None, author, "configure",
                         remote=remote, interval_minutes=5)

    def tick(self):
        run_inline(self.jobs.tick(self.lib))

    def test_overlapping_search_and_library_share_one_physical_copy(self):
        def illustrated(key,author,count):
            assets = tuple(Artifact("media",f"image-{i}.png","image/png",f"{key} pixels {i}".encode())
                           for i in range(count))
            body = "\n".join(f"![[docsrc-asset:{a.digest}]]" for a in assets)
            note = packet(key,key,body,authors=(author,))
            note = replace(note,assets=(*note.assets,*assets))
            return self.lib.save(LOCAL_OWNER,IntakeRequest(key,"reference",AdmissionPolicy.AUTO_SAVE,note))

        # Start with a small import, then cross Git's default unpack threshold.
        shared = illustrated("Shared","Alice",1)
        private = illustrated("Private","Bob",55)
        illustrated("Private2","Bob",55)
        self.jobs.change(self.lib,"reference",None,"configure",query="from:Alice",remote="git@backup:author.git")
        self.configure()
        self.tick()
        self.assertEqual(list(self.state.glob("*/objects")),[self.repo/"objects"])
        self.assertEqual(git(self.repo,"rev-parse","--is-bare-repository").strip(),b"true")
        counts = dict(row.split(": ") for row in git(self.repo,"count-objects","-v").decode().splitlines())
        unique = git(self.repo,"cat-file","--batch-all-objects","--batch-check=%(objectname)").splitlines()
        self.assertEqual(int(counts["count"])+int(counts["in-pack"]),len(unique))
        self.assertEqual(git(self.author,"rev-parse","main:"+shared.markdown_path),
                         git(self.remote,"rev-parse","main:"+shared.markdown_path))
        self.assertEqual(len(git(self.author,"ls-tree","-r","main").splitlines()),2)
        self.assertIn(private.markdown_path.encode(),git(self.remote,"ls-tree","-r","main"))

        # Repack all branches together, then advance both independently.
        git(self.repo,"gc","--quiet")
        self.save("Next")
        self.jobs = git_backup.Backups()
        self.tick()
        tips = set()
        histories = []
        for remote in (self.author,self.remote):
            self.assertEqual(git(remote,"for-each-ref","--format=%(refname)").splitlines(),[b"refs/heads/main"])
            tips.add(git(remote,"rev-parse","main").strip())
            history = set(git(remote,"rev-list","main").splitlines())
            self.assertEqual(len(history),2)
            histories.append(history)
            # Check even unreachable objects received by the remote.
            objects = git(remote,"cat-file","--batch-all-objects","--batch-check=%(objectname)").splitlines()
            self.assertEqual(set(objects),set(git(remote,"rev-list","--objects","--no-object-names","main").splitlines()))
        self.assertTrue(histories[0].isdisjoint(histories[1]))
        self.assertNotIn(b"Private",git(self.author,"rev-list","--objects","main"))
        self.assertEqual(set(git(self.repo,"for-each-ref","--format=%(objectname)","refs/heads").splitlines()),tips)

    def test_identical_initial_selections_have_independent_roots(self):
        self.save("Shared")
        self.configure()
        self.jobs.change(self.lib,"reference",None,"configure",query="from:Alice",remote="git@backup:author.git")
        with patch.object(git_publish,"time") as clock:
            clock.time.return_value=1767225600
            self.tick()
        self.assertEqual(git(self.author,"rev-parse","main^{tree}"),git(self.remote,"rev-parse","main^{tree}"))
        self.assertNotEqual(git(self.author,"rev-parse","main"),git(self.remote,"rev-parse","main"))
        self.assertEqual(len(git(self.repo,"rev-list","--all","--max-parents=0").splitlines()),2)

    def test_changing_remote_leaves_previous_history_behind(self):
        old = self.save("Old")
        self.configure()
        self.tick()
        withdraw(self.lib,LOCAL_OWNER,old.document_id,old.version_id)
        current = self.save("Current")
        self.configure("git@backup:author.git")
        self.tick()
        self.assertEqual(git(self.author,"rev-list","--count","main").strip(),b"1")
        self.assertEqual(git(self.author,"ls-tree","-r","--name-only","main").decode().splitlines(),
                         [current.markdown_path])
        old_blob = git(self.remote,"rev-parse","main:"+old.markdown_path).strip()
        self.assertNotIn(old_blob,git(self.author,"cat-file","--batch-all-objects","--batch-check=%(objectname)"))
        self.configure()
        self.tick()
        self.assertEqual(git(self.remote,"rev-list","--count","main").strip(),b"2")
        self.assertEqual(git(self.remote,"rev-parse","main^:"+old.markdown_path).strip(),old_blob)

    def test_interval_batches_updates_and_retains_only_surviving_media(self):
        asset = Artifact("media","image.png","image/png",b"synthetic pixels")
        note = packet("image","image","Hidden raw input",authors=("Alice",))
        note = replace(note,markdown=f"Read ![[docsrc-asset:{asset.digest}]]".encode(),assets=(*note.assets,asset))
        saved = self.lib.save(LOCAL_OWNER,IntakeRequest("image","reference",AdmissionPolicy.AUTO_SAVE,note))
        path = next(row["path"] for row in self.lib._artifacts(saved.version_id) if row["sha256"]==asset.digest)
        self.configure()
        with patch.object(git_backup,"time") as clock:
            clock.monotonic.return_value=0
            self.tick()
            self.save("Second")
            self.save("Third")
            clock.monotonic.return_value=299
            self.tick()
            self.assertEqual(git(self.remote,"rev-list","--count","main").strip(),b"1")
            clock.monotonic.return_value=300
            self.tick()
            self.assertEqual(git(self.remote,"rev-list","--count","main").strip(),b"2")
            self.assertEqual(git(self.remote,"show","main:"+path),asset.data)
            withdraw(self.lib,LOCAL_OWNER,saved.document_id,saved.version_id)
            clock.monotonic.return_value=600
            self.tick()
            self.assertNotIn(path.encode(),git(self.remote,"ls-tree","-r","main"))
            self.assertEqual(self.jobs.status(self.state)["targets"][0]["documents"],2)

    def test_damaged_receipt_blocks_only_its_destination(self):
        self.save("First")
        self.configure()
        self.configure("git@backup:author.git","Alice")
        self.tick()
        target,other = git_backup.settings(self.state).targets
        receipt = self.repo/"receipts"/(target.key+".json")
        self.save("Second")
        misplaced = self.repo/"receipts"/(other.key+".json")
        for invalid in (b'{"digest":0}',misplaced.read_bytes()):
            receipt.write_bytes(invalid)
            self.jobs = git_backup.Backups()
            self.tick()
            self.assertIn("receipt",self.jobs.status(self.state)["targets"][0]["error"])
        self.assertEqual(git(self.remote,"rev-list","--count","main").strip(),b"1")
        self.assertEqual(git(self.author,"rev-list","--count","main").strip(),b"2")

    def test_library_search_uses_same_predicates_and_withdrawal_removes_last_note(self):
        from docsrc.core.catalog import Catalog
        test_query = 'type:document tag:science -from:Bob "neutrino"'
        for key,author,tags in (("A","Alice",["science/top"]),("B","Bob",["science"]),
                                ("C","Alice",["other"])):
            doc = packet(key,key,"neutrino",authors=(author,),tags=tags)
            self.lib.save(LOCAL_OWNER,IntakeRequest(key,"reference",AdmissionPolicy.AUTO_SAVE,doc))
        self.save("Other")
        search = Catalog(self.lib).search(LOCAL_OWNER,query=test_query)["items"]
        self.assertEqual(len(search),1)
        self.jobs.change(self.lib,"reference",None,"configure",query=test_query,remote="git@backup:vault.git")
        self.tick()
        row = search[0]
        self.assertEqual(git(self.remote,"ls-tree","-r","--name-only","main").decode().splitlines(),
                         [row["visible_markdown_path"]])
        withdraw(self.lib,LOCAL_OWNER,row["document_id"],row["version_id"])
        self.tick()  # Before the interval expires.
        self.assertEqual(git(self.remote,"rev-list","--count","main").strip(),b"1")
        self.jobs.change(self.lib,"reference",None,"check",query=test_query)
        self.tick()
        self.assertEqual(git(self.remote,"ls-tree","-r","main"),b"")

    def test_metadata_correction_moves_the_note_between_selections(self):
        from docsrc.core.metadata_edit import MetadataEdit, correct_metadata
        create_collection(self.lib.db,"other",library=self.vault)
        self.save("Private",collection="other")
        before = self.save("Shared")
        self.jobs.change(self.lib,"reference",None,"configure",remote="git@backup:vault.git")
        self.configure("git@backup:author.git","Alice")
        self.tick()
        after = correct_metadata(self.lib,LOCAL_OWNER,MetadataEdit(before.document_id,before.version_id,
            "correct",title="Updated",authors=("Bob",),tags=("research",)))
        self.jobs = git_backup.Backups()
        self.tick()
        self.assertEqual(git(self.author,"ls-tree","-r","main"),b"")
        self.assertEqual(git(self.remote,"ls-tree","-r","--name-only","main").decode().splitlines(),
                         [after.markdown_path])
        current = git(self.remote,"show","main:"+after.markdown_path)
        self.assertEqual(current,(self.vault/after.markdown_path).read_bytes())
        self.assertIn(b"Updated",current)

    def test_linked_media_in_individual_notes_and_combined_file_only(self):
        asset = Artifact("media","image.png","image/png",b"synthetic pixels")
        extra = Artifact("media","extra.png","image/png",b"unlinked media")
        note = packet("image","image","Hidden raw input",authors=("Alice",))
        note = replace(note,markdown=f"Read ![[docsrc-asset:{asset.digest}]]".encode(),assets=(*note.assets,asset,extra))
        saved = self.lib.save(LOCAL_OWNER,IntakeRequest("image","reference",AdmissionPolicy.AUTO_SAVE,note))
        self.configure("git@backup:author.git","Alice")
        self.tick()
        path = next(row["path"] for row in self.lib._artifacts(saved.version_id) if row["sha256"]==asset.digest)
        self.assertEqual(git(self.author,"show","main:"+path),asset.data)
        self.assertIn(f"![[./{path}]]".encode(),git(self.author,"show","main:all.md"))
        self.assertEqual(set(git(self.author,"ls-tree","-r","--name-only","main").decode().splitlines()),
                         {saved.markdown_path,path,"all.md"})

    def test_failed_push_does_not_queue_stale_notes_or_stop_other_destinations(self):
        first = self.save("First")
        self.configure()
        self.configure("git@backup:author.git","Alice")
        with patch("docsrc.core.git_publish._git",wraps=git_publish._git) as commands:
            self.remote.rename(self.root/"offline")
            self.tick()
            self.assertTrue(any(c.args[1]=="push" for c in commands.call_args_list))
        status = self.jobs.status(self.state)
        self.assertIn("Git push failed",status["targets"][0]["error"])
        self.assertNotIn("sensitive-transport-output",json.dumps(status))
        self.assertIsNone(status["targets"][0]["last_push"])
        self.assertIsNotNone(status["targets"][1]["last_push"])
        withdraw(self.lib,LOCAL_OWNER,first.document_id,first.version_id)
        self.save("Latest")
        (self.root/"offline").rename(self.remote)
        self.jobs = git_backup.Backups()
        self.tick()
        self.assertEqual(git(self.remote,"rev-list","--count","main").strip(),b"1")
        self.assertNotIn(b"First",git(self.remote,"ls-tree","-r","--name-only","main"))
        self.assertIsNone(self.jobs.status(self.state)["targets"][0]["error"])

    def test_validation_and_integrity_fail_closed(self):
        saved = self.save("Note")
        for url in ("https://host/repo","/local","file:///repo","ext::command","-oProxyCommand=a:b",
                    "ssh://user:password@host/repo","ssh://host:99999/a","git@host:../x","git@host:rep\no"):
            with self.subTest(url=url),self.assertRaises(CoreError):
                self.configure(url)
        with self.assertRaises(CoreError):
            self.jobs.change(self.lib,"reference",None,"configure",query="bad:filter",remote="git@backup:vault.git")
        self.assertEqual(self.jobs.status(self.state)["targets"],[])
        self.configure()
        with self.assertRaises(CoreError):
            self.configure(author="Alice")
        with self.assertRaises(CoreError):
            self.jobs.change(self.lib,None,None,"remove",revision=0)
        note = self.vault/saved.markdown_path
        original = note.read_bytes()
        note.write_bytes(b"edited file")
        self.tick()
        self.assertIn("verification failed",self.jobs.status(self.state)["targets"][0]["error"])
        self.assertEqual(git(self.remote,"branch"),b"")
        note.write_bytes(original)
        self.jobs.change(self.lib,None,None,"check")
        self.tick()
        self.assertEqual(git(self.remote,"show","main:"+saved.markdown_path),original)

    def test_exact_author_key_does_not_expand_another_accounts_display_name(self):
        from docsrc.acquisition.tweet import tweet
        from test_twitter_timeline import node
        for sid, handle, label in ((42,"alice","Alice"),(43,"another","Alice")):
            focal=node(sid,author=handle)
            focal["author"]["name"]=label
            record=Artifact("tweet_record","timeline-content.json","application/json",json.dumps(focal).encode())
            content=tweet(focal["url"],record=record,include_thread=False,media_mode="none")
            self.lib.save(LOCAL_OWNER,IntakeRequest(str(sid),"reference",AdmissionPolicy.AUTO_SAVE,content))
        self.configure("git@backup:author.git","@alice")
        self.tick()
        timeline=git(self.author,"show","main:all.md")
        self.assertIn(b"Synthetic post 42",timeline)
        self.assertNotIn(b"Synthetic post 43",timeline)
        self.assertEqual(len(git(self.author,"ls-tree","-r","--name-only","main").splitlines()),2)

    def test_withdrawal_during_preparation_and_ambiguous_push_recovery(self):
        saved = self.save("Withdrawn")
        self.configure()
        def during_prepare(repo,*args,**kwargs):
            result = original(repo,*args,**kwargs)
            if args[0]=="fast-import":
                withdraw(self.lib,LOCAL_OWNER,saved.document_id,saved.version_id)
            return result
        original = git_publish._git
        with patch.object(git_publish,"_git",side_effect=during_prepare):
            self.tick()
        self.assertEqual(git(self.remote,"branch"),b"")
        self.assertIn("changed during preparation",self.jobs.status(self.state)["targets"][0]["error"])
        self.save("Current")
        self.configure("git@backup:author.git","Alice")
        def lost_reply(repo,*args,**kwargs):
            result = original(repo,*args,**kwargs)
            if args[0]=="push" and "git@backup:vault.git" in args:
                raise git_publish.PublishError("Lost SSH connection")
            return result
        self.jobs.change(self.lib,None,None,"check")
        with patch.object(git_publish,"_git",side_effect=lost_reply):
            self.tick()
        self.assertIsNone(self.jobs.status(self.state)["targets"][0]["last_push"])
        head = git(self.remote,"rev-parse","main").decode().strip()
        other = git(self.author,"rev-parse","main").decode().strip()
        self.assertEqual(git(self.repo,"for-each-ref","--format=%(objectname)","refs/heads").decode().splitlines(),[other])
        self.assertEqual(git(self.repo,"for-each-ref","--format=%(objectname)","refs/docsrc/pending").decode().splitlines(),[head])
        git(self.repo,"gc","--quiet")
        self.jobs = git_backup.Backups()
        self.tick()
        self.assertEqual(self.jobs.status(self.state)["targets"][0]["commit"],head)
        self.assertEqual(git(self.repo,"for-each-ref","refs/docsrc/pending"),b"")
        self.assertEqual(set(git(self.repo,"for-each-ref","--format=%(objectname)","refs/heads").decode().splitlines()),
                         {head,other})
        self.assertEqual(git(self.remote,"rev-list","--count","main").strip(),b"1")
        self.assertNotIn(b"Withdrawn",git(self.remote,"ls-tree","-r","--name-only","main"))

    def test_independent_remote_change_is_never_overwritten(self):
        self.save("First")
        self.configure()
        self.tick()
        old = git(self.remote,"rev-parse","main").strip()
        git(self.remote,"update-ref","-d","refs/heads/main")
        self.save("Next")
        self.jobs.change(self.lib,None,None,"check")
        self.tick()
        self.assertIn("changed independently",self.jobs.status(self.state)["targets"][0]["error"])
        self.assertEqual(git(self.remote,"branch"),b"")
        git(self.remote,"update-ref","refs/heads/main",old)
        self.jobs.change(self.lib,None,None,"check")
        self.tick()
        self.assertEqual(git(self.remote,"rev-parse","main^").strip(),old)

    def test_vault_and_author_are_independent_and_restart_skips_unchanged(self):
        create_collection(self.lib.db, "elsewhere", library=self.vault)
        later = self.save("Later", published="2025-01-02")
        earlier = self.save("Earlier", published="2025-01-01")
        bob = self.save("Unrelated", "Bob")
        other = self.save("Other", collection="elsewhere")
        (self.vault/"reference"/"unowned").write_text("unowned")
        (self.state/"secret").write_text("secret")
        git(self.vault, "init", "-q")
        git(self.vault, "add", "reference/unowned")
        index = (self.vault/".git/index").read_bytes()
        self.configure()
        self.configure("git@backup:author.git", "@Alice")
        self.tick()
        for item in (later, earlier, bob, other):
            self.assertEqual(git(self.remote, "show", "main:"+item.markdown_path),
                             (self.vault/item.markdown_path).read_bytes())
        self.assertNotIn(b"unowned", git(self.remote, "ls-tree", "-r", "main"))
        self.assertEqual(index, (self.vault/".git/index").read_bytes())
        paths = git(self.author, "ls-tree", "-r", "--name-only", "main").decode().splitlines()
        self.assertEqual({p for p in paths if p.endswith(".md")}, {"all.md",later.markdown_path,earlier.markdown_path})
        timeline = git(self.author, "show", "main:all.md")
        self.assertLess(timeline.index(b"Body of Earlier"), timeline.index(b"Body of Later"))
        self.assertNotIn(b"Other", timeline)
        self.assertNotIn(b"Unrelated", timeline)
        self.jobs = git_backup.Backups()
        with patch("subprocess.Popen", side_effect=AssertionError("unchanged backup invoked Git")):
            self.tick()
        delete(self.lib, LOCAL_OWNER, later.document_id, plan_delete(self.lib,LOCAL_OWNER,later.document_id)["digest"])
        self.jobs = git_backup.Backups()
        self.tick()
        self.assertNotIn(b"Later", git(self.author, "show", "main:all.md"))
        for repo in (self.remote, self.author):
            self.assertNotIn(later.markdown_path.encode(),git(repo,"ls-tree","-r","--name-only","main"))
            self.assertEqual(git(repo,"rev-list","--count","main").strip(),b"2")
            self.assertIn(b"Later",git(repo,"show","main^:"+later.markdown_path))
