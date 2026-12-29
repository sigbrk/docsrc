"""Large immutable files prepared outside the service's registry writer.

A workflow owns its scratch files until it finishes. Workers never touch the
registry, a managed destination, or another workflow's scratch. The writer
still owns every intent, no-clobber link, directory sync and commit.
"""
from __future__ import annotations

from collections import Counter
from contextvars import ContextVar
import hashlib
import os
import re
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from uuid import uuid4

from .commands import Conflict, IntegrityError
from .io_steps import IO
from .models import AcquisitionRequest, DocumentPacket


class FileIO(IO):
    """Pure local storage work allowed on a non-network command."""


# Scheduling boundary, independent of the installation's admission limits.
BULK = 256 * 1024
current: ContextVar[FileWork | None] = ContextVar("file_work", default=None)


def _stamp(path: Path) -> tuple[int, ...]:
    try:
        s = path.lstat()
    except OSError as exc:
        raise IntegrityError('prepared file is no longer available') from exc
    if not stat.S_ISREG(s.st_mode):
        raise IntegrityError("expected a regular prepared file")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _check(path: Path, stamp: tuple[int, ...]) -> None:
    if _stamp(path) != stamp:
        raise IntegrityError("file changed after verification")


def _link(source, stamp, destination):
    from .filesystem import fsync_dir
    _check(source, stamp)
    os.link(source, destination, follow_symlinks=False)
    fsync_dir(destination.parent)
    source.unlink()
    fsync_dir(source.parent)
    published = _stamp(destination)
    # Linking changes ctime. The candidate must still be the verified inode.
    if published[:-1] != stamp[:-1]:
        raise IntegrityError("file changed during publication")
    return published


def _prefix(installation_id):
    return f".docsrc-prepare-{installation_id}-"


def recover_scratch(installation) -> None:
    """Only before accepting work, while holding the installation lock."""
    prefix = _prefix(installation.id)
    for root in (installation.work, installation.library / ".docsrc"):
        for path in root.glob(prefix + "????????"):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                continue
            files = list(path.iterdir())
            if all(re.fullmatch(r"[0-9a-f]{32}|\.docsrc-[a-z0-9_]{8}", f.name)
                   and stat.S_ISREG(f.lstat().st_mode) for f in files):
                for f in files:
                    f.unlink()
                path.rmdir()


class FileWork:
    def __init__(self):
        self.proofs = {}
        self.deletion_proofs = {}
        self.files = {}
        self.digests = {}
        self.scratch = {}
        self.directories = {}
        self.work = None
        self.vault = None

    def close(self) -> None:
        for directory in self.directories.values():
            directory.cleanup()
        self.directories.clear()
        self.proofs.clear()
        self.deletion_proofs.clear()
        self.files.clear()
        self.scratch.clear()
        self.digests.clear()

    def directory(self, base: Path, installation_id: str) -> Path:
        if base not in self.directories:
            self.directories[base] = TemporaryDirectory(dir=base, prefix=_prefix(installation_id))
        return Path(self.directories[base].name)

    def verified(self, path: Path, digest: str, size: int) -> bool:
        if path in self.files:
            return self.read(path, digest, size) is not None
        if (stamp := self.proofs.get((path, digest, size))) is None:
            return False
        _check(path, stamp)
        return True

    def read(self, path: Path, digest: str, size: int) -> bytes | None:
        record = self.files.get(path)
        if record is None:
            return None
        stamp, expected, data = record
        if digest != expected or len(data) != size:
            raise IntegrityError("managed file does not match its manifest")
        _check(path, stamp)
        return data

    def publish_work(self, source: Path, target: Path, data: bytes) -> bool:
        # A flushed Save intent is recoverable from either the numbered work
        # file or its synced destination. Transfer only that disposable file,
        # never another owner's staged, forwarded or archived copy.
        if source not in self.files or source.parent.parent != self.work:
            return False
        stamp, digest, prepared = self.files[source]
        if prepared is not data or stamp[0] != target.parent.stat().st_dev:
            return False
        self.files[target] = _link(source, stamp, target), digest, data
        del self.files[source]
        return True

    def publish(self, path: Path, data: bytes) -> bool:
        known = self.digests.get(id(data))
        if known is None:
            return False
        digest = known[1]
        if path.is_relative_to(self.vault):
            role = "library"
        elif path.is_relative_to(self.work) and path.parent.name.startswith("group-"):
            role = "group"
        else:
            role = "private"
        copies = self.scratch.get((role, digest))
        if not copies:
            return False
        source, stamp = copies.pop()
        self.files[path] = _link(source, stamp, path), digest, data
        return True


def moved(source, target):
    batch = current.get()
    if batch is None or source not in batch.files:
        return
    before, digest, data = batch.files.pop(source)
    after = _stamp(target)
    if after[:-1] != before[:-1]:
        raise IntegrityError("file changed while moving")
    batch.files[target] = after, digest, data


def _prove(reads):
    # A pull, acknowledgment or expiry checks bytes but need not hold
    # hundreds of MiB per attachment in memory until the writer resumes.
    from .deletion_io import directory, verify_at
    proofs = {}
    for path, digest, size in reads:
        before = _stamp(path)
        with directory(path.parent, ()) as fd:
            verify_at(fd, path.name, digest, size)
        _check(path, before)
        proofs[path, digest, size] = before
    return proofs


def prove(reads):
    batch = current.get()
    if batch is None:
        return False
    pending = [entry for entry in dict.fromkeys(reads)
               if entry[2] >= BULK and not batch.verified(*entry)]
    if not pending:
        return False
    batch.proofs.update((yield FileIO(lambda: _prove(pending))))
    return True


def check(path, digest, size):
    from .filesystem import verify
    batch = current.get()
    if batch is None or not batch.verified(path, digest, size):
        verify(path, digest, size)


def prepared_bytes(blobs):
    batch = current.get()
    if batch is None:
        return 0
    return sum(len(data) for digest, data in blobs.items() if batch.scratch.get(("private", digest)))


def release():
    """End one independent item in a multi-request workflow."""
    if (batch := current.get()) is not None:
        batch.close()


def _blobs(value):
    if isinstance(value, DocumentPacket):
        yield value.markdown
        for a in (*value.assets, *value.observation_assets):
            yield a.data
    elif isinstance(value, AcquisitionRequest):
        if value.file:
            yield value.file.data
        for a in (*value.evidence, *value.observation_assets):
            yield a.data
    elif isinstance(value, bytes):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _blobs(item)


def _write_copy(directory: Path, data: bytes, digest: str):
    from .filesystem import write_new
    path = directory / uuid4().hex
    write_new(path, data)
    entry = (path, digest, len(data))
    return path, _prove([entry])[entry]


def _prepare(values, reads, directories, available):
    from .filesystem import verify
    files = {}
    digests = {}
    scratch = {}
    for path, digest, size in reads:
        before = _stamp(path)
        data = verify(path, digest, size)
        _check(path, before)
        files[path] = before, digest, data
        digests[id(data)] = data, digest
    for data in values:
        digests[id(data)] = data, hashlib.sha256(data).hexdigest()
    counts = Counter(digests[id(data)][1] for data in values)
    for data, digest in digests.values():
        for role, directory in directories.items():
            key = role, digest
            if key in scratch:
                continue
            copies = 1 if role == "group" else counts.get(digest, 1)
            for _ in range(available.get(key, 0), copies):
                scratch.setdefault(key, []).append(_write_copy(directory, data, digest))
    return files, digests, scratch


def prepare(library, value=None, *, reads=(), roles=("private",)):
    """Suspend only before mutation. Callers recheck their fences on resume."""
    batch = current.get()
    if batch is None:
        return False
    batch.work = library.installation.work
    batch.vault = library.installation.library
    pending = []
    cached = []
    for path, digest, size in dict.fromkeys(reads):
        if size < BULK:
            continue
        data = batch.read(path, digest, size)
        if data is None:
            pending.append((path, digest, size))
        elif roles:
            cached.append(data)
    available = {k:len(copies) for k, copies in batch.scratch.items()}
    values = [data for data in _blobs((value, cached)) if len(data) >= BULK]
    needed = Counter(batch.digests[id(data)][1] for data in values if id(data) in batch.digests)
    if (not pending and sum(needed.values()) == len(values) and
            all(available.get((role, digest), 0) >= (1 if role == "group" else count)
                for digest, count in needed.items() for role in roles)):
        return False
    directories = {role: batch.directory(batch.vault / ".docsrc" if role == "library" else batch.work, library.installation.id)
                   for role in roles}
    files, digests, scratch = yield FileIO(lambda: _prepare(values, pending, directories, available))
    batch.files.update(files)
    batch.digests.update(digests)
    for key, copies in scratch.items():
        batch.scratch.setdefault(key, []).extend(copies)
    return True


def version_files(library, version):
    return [(library._path(a["path"]), a["sha256"], a["size"])
            for a in library._artifacts(version) if a["size"] >= BULK]


def prepare_version(library, version):
    if current.get() is not None:
        return (yield from prepare(library, reads=version_files(library, version), roles=()))


def payload_files(directory, plan):
    from .deletion import _stage_entries
    return [(directory / digest, digest, size) for digest, size in _stage_entries(plan).items() if size >= BULK]


def prepare_save(library, collection, value, *, group=False):
    if current.get() is None:
        return
    roles = ("private", "group") if group else ("private",)
    if library.installation.work.stat().st_dev != library.installation.library.stat().st_dev:
        roles += ("library",)
    yield from prepare(library, value, roles=roles)
    reads = []
    for packet in value if isinstance(value, tuple) else (value,):
        if isinstance(packet, DocumentPacket):
            doc = library._document(collection, packet.identity)
            if doc and doc["current_version_id"]:
                reads.extend(version_files(library, doc["current_version_id"]))
    # Attachments can already be owned by another document or observation.
    for data in _blobs(value):
        if len(data) >= BULK:
            digest = current.get().digests[id(data)][1]
            for row in library.db.execute("""SELECT a.path FROM artifacts a
                    JOIN versions v ON v.id=a.version_id JOIN documents d ON d.id=v.document_id
                    WHERE d.collection=? AND a.sha256=? UNION SELECT path FROM observation_artifacts
                    WHERE collection=? AND sha256=?""", (collection, digest, collection, digest)):
                reads.append((library._path(row[0]), digest, len(data)))
    yield from prepare(library, reads=reads, roles=())


def prepare_review(stage, collection, candidate, *, destination=None):
    if current.get() is None:
        return
    row = stage._row(collection, candidate)
    reads = []
    for column in ("input_payload", "prepared_payload"):
        if row[column]:
            reads.extend(payload_files(*stage._payload(row, column)))
    yield from prepare(stage.library, reads=reads, roles=())
    if row["prepared_payload"] and destination:
        packets = stage._packets(row)
        if destination == "archive":
            yield from prepare_save(stage.library, collection, packets, group=True)
        else:
            yield from prepare(stage.library, packets)
    if stage._row(collection, candidate)["revision"] != row["revision"]:
        raise Conflict("candidate changed during file preparation")


def prepare_receipt(library, actor, collection, request):
    if current.get() is None:
        return
    args = actor, collection, request
    row = library.db.execute("SELECT version_id FROM requests WHERE (actor,collection,id)=(?,?,?)", args).fetchone()
    if row is None or not row[0]:
        from .staging import Staging
        stage = library.db.execute("""SELECT c.* FROM stage_requests r JOIN stage_candidates c
            ON r.collection=c.collection AND c.id=r.candidate_id
            WHERE (r.actor,r.collection,r.id)=(?,?,?)""",args).fetchone()
        if stage is not None:
            if stage["state"] in ("inbox", "filtered"):
                yield from prepare_review(Staging(library),collection,stage["id"])
                return
            if stage["state"]!="promoted":
                return
            args = stage["promotion_actor"], collection, stage["promotion_id"]
        for child in library.db.execute("""SELECT id FROM acquisition_requests
                WHERE (actor,collection,parent_id)=(?,?,?)""",args).fetchall():
            yield from prepare_receipt(library, args[0], collection, child[0])
        return
    reads = version_files(library, row[0])
    for path, digest, size in library.db.execute("""SELECT path,sha256,size FROM observation_artifacts
            WHERE (actor,collection,request_id)=(?,?,?) AND size>=?""", (*args, BULK)):
        reads.append((library._path(path), digest, size))
    yield from prepare(library, reads=reads, roles=())
