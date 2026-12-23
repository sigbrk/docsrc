"""Prepare a selected collection for the ordinary offline host handoff."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
from typing import BinaryIO, Callable
from uuid import UUID, uuid4

from .collection_split import SERVER_WORKSPACES, create_split
from .collection_transfer import (
    DIGEST, HEX_ID, _matching_handoff, _open_bundle, _state,
    commit_transfer, export_transfer, import_transfer, plan_transfer,
)
from .collections import (
    collection_name, local_collection_actor, local_installation_actor, normalize_collection_name,
    select_collection, storage_key, validate_collection_id, validate_vault_folder,
)
from .commands import Conflict, CoreError, IntegrityError
from .filesystem import checked_dir, fsync_dir, read_regular, write_new
from .installation import normalized_root, open_installation, open_read_snapshot, require_migration_ready, writer_lock
from .library import Library
from .models import fingerprint


DEFAULT_RETENTION_DAYS = 14
MAX_RETENTION_DAYS = 365
_RETENTION_FILE = "server-transfer-retention.json"
_SSH_STARTED = "ssh-copy-started"
_ACTIVATION_CONFIRMED = "activation-confirmed"


def _valid_retention(days: int | None) -> bool:
    return days is None or (type(days) is int and 1 <= days <= MAX_RETENTION_DAYS)


def retention_settings(state: Path) -> dict:
    path = state / _RETENTION_FILE
    if not os.path.lexists(path):
        return {"revision": 0, "retention_days": DEFAULT_RETENTION_DAYS}
    settings = json.loads(read_regular(path, 1024))
    if (not isinstance(settings, dict) or set(settings) != {"revision", "retention_days"}
            or type(settings["revision"]) is not int or settings["revision"] < 1
            or not _valid_retention(settings["retention_days"])):
        raise IntegrityError("invalid server transfer retention settings")
    return settings


def set_retention(state: Path, days: int | None, *, revision: int) -> dict:
    """Save installation-local storage policy under the installation writer."""
    if not _valid_retention(days):
        raise ValueError("invalid server transfer retention period")
    if retention_settings(state)["revision"] != revision:
        raise Conflict("server transfer retention settings changed; refresh and try again")
    settings = {"revision": revision + 1, "retention_days": days}
    with tempfile.TemporaryDirectory(prefix=".transfer-settings-", dir=state) as temporary:
        path = Path(temporary) / _RETENTION_FILE
        write_new(path, json.dumps(settings).encode())
        os.replace(path, state / _RETENTION_FILE)
    fsync_dir(state)
    return settings


def _private_directory(path: Path, *, create: bool = False) -> None:
    checked_dir(path, create=create)
    info = path.lstat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise IntegrityError("server-transfer workspace must be private and owned by the installation user")


def _workspace(state: Path, workspace_id: str, *, create: bool = False) -> Path:
    if not _valid_workspace_id(workspace_id):
        raise ValueError("invalid server-transfer workspace ID")
    root = state / SERVER_WORKSPACES
    _private_directory(root, create=create)
    workspace = root / workspace_id
    _private_directory(workspace, create=create)
    return workspace


def _valid_workspace_id(value: str) -> bool:
    return bool(HEX_ID.fullmatch(value) or DIGEST.fullmatch(value))


@contextmanager
def _locked_workspace(workspace: Path, *, record_use: bool = False):
    before = workspace.lstat()
    with writer_lock(workspace):
        if not os.path.samestat(before, workspace.lstat()):
            raise Conflict("server-transfer workspace changed; retry the command")
        try:
            yield
        finally:
            if record_use:
                os.utime(workspace / "instance.lock", None, follow_symlinks=False)


def _read_plan(workspace: Path) -> dict:
    plan = json.loads(read_regular(workspace / "selection.json", 4096))
    if (not isinstance(plan, dict) or set(plan) != {"source_installation", "source_collection", "collection", "options"}
            or not all(isinstance(value, str) for value in plan.values())
            or not HEX_ID.fullmatch(plan["source_installation"]) or not DIGEST.fullmatch(plan["options"])):
        raise IntegrityError("invalid saved server-transfer selection")
    try:
        collection = UUID(plan["collection"])
        valid = collection.version == 4 and str(collection) == plan["collection"]
    except ValueError:
        valid = False
    if not valid:
        raise IntegrityError("invalid saved server-transfer selection")
    validate_collection_id(plan["source_collection"])
    return plan


def _workspace_paths(state: Path):
    root = state / SERVER_WORKSPACES
    if os.path.lexists(root):
        _private_directory(root)
        yield from root.iterdir()


def _workspace_times(workspace: Path) -> tuple[float, float]:
    prepared = (workspace / "selection.json").lstat().st_mtime
    lock = workspace / "instance.lock"
    last_used = max(prepared, workspace.lstat().st_mtime, lock.lstat().st_mtime if lock.exists() else 0)
    return prepared, last_used


def _workspace_status(workspace: Path, plan: dict) -> tuple[str | None, str]:
    split = workspace / "split"
    bundle_ready = os.path.lexists(workspace / "bundle")
    protected = any(os.path.lexists(workspace / name) for name in (_SSH_STARTED, "ssh-handoff.json"))
    confirmed = workspace / _ACTIVATION_CONFIRMED
    activated = os.path.lexists(confirmed)
    if activated:
        read_regular(confirmed, 0)
    name = None
    if bundle_ready or os.path.lexists(split / "state"):
        try:
            _private_directory(split)
            with open_read_snapshot(split / "state") as (_, db):
                collection = plan["collection"]
                name = collection_name(db, local_collection_actor(db, collection), collection)["display_name"]
                transfer = _state(db, collection)
                protected = protected or bool(transfer and transfer["state"] == "retired")
        except (CoreError, OSError, ValueError, sqlite3.Error):
            if not (activated or protected):
                raise
    if activated:
        return name, "activated"
    if protected:
        return name, "unconfirmed"
    return name, "ready" if bundle_ready else "preparing"


def _workspace_bytes(workspace: Path) -> int:
    total = 0
    for folder, _, files in os.walk(workspace, followlinks=False):
        for name in files:
            try:
                info = (Path(folder) / name).lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def transfer_storage(state: Path, installation_id: str) -> dict:
    settings = retention_settings(state)
    days = settings["retention_days"]
    items = []

    def timestamp(value: float) -> str:
        return datetime.fromtimestamp(value, timezone.utc).isoformat()

    for workspace in _workspace_paths(state):
        if not _valid_workspace_id(workspace.name):
            continue
        try:
            _private_directory(workspace)
            plan = _read_plan(workspace)
            if plan["source_installation"] != installation_id:
                continue
            prepared, last_used = _workspace_times(workspace)
        except (CoreError, OSError, ValueError):
            continue
        try:
            name, status = _workspace_status(workspace, plan)
        except (CoreError, OSError, ValueError, sqlite3.Error):
            name, status = None, "unavailable"
        size = _workspace_bytes(workspace)
        if not workspace.exists():
            continue
        expires = timestamp(last_used + days * 86400) if days is not None and status in {
            "activated", "preparing", "ready",
        } else None
        items.append({"workspace": workspace.name, "display_name": name, "status": status,
                      "bytes": size, "prepared_at": timestamp(prepared), "last_used_at": timestamp(last_used),
                      "expires_at": expires})
    items.sort(key=lambda item: (item["prepared_at"], item["workspace"]), reverse=True)
    return {**settings, "workspaces": items, "total_bytes": sum(item["bytes"] for item in items)}


def expire_workspaces(state: Path, installation_id: str, *, now: float | None = None) -> None:
    """Reclaim expired private copies without taking the installation writer."""
    if now is None:
        now = time.time()
    days = retention_settings(state)["retention_days"]
    for workspace in _workspace_paths(state):
        try:
            if workspace.name.startswith(".expired-") and HEX_ID.fullmatch(workspace.name[9:]):
                # A previous sweep detached this directory before deleting it.
                _private_directory(workspace)
                shutil.rmtree(workspace)
                fsync_dir(workspace.parent)
                continue
            if days is None or not _valid_workspace_id(workspace.name):
                continue
            _private_directory(workspace)
            if now < _workspace_times(workspace)[1] + days * 86400:
                continue
            with _locked_workspace(workspace):
                plan = _read_plan(workspace)
                if plan["source_installation"] != installation_id:
                    continue
                _, status = _workspace_status(workspace, plan)
                if status not in {"activated", "preparing", "ready"}:
                    continue
                current = retention_settings(state)["retention_days"]
                if current is None or now < _workspace_times(workspace)[1] + current * 86400:
                    continue
                expired = workspace.with_name(".expired-" + uuid4().hex)
                workspace.rename(expired)
                fsync_dir(expired.parent)
            shutil.rmtree(expired)
            fsync_dir(expired.parent)
        except (CoreError, OSError, ValueError, sqlite3.Error):
            # Busy, concurrently removed or unreadable workspaces stay safe.
            continue


def prepare(state: Path, collection: str | None, *, confirmed: str, include_native: bool = True,
            include_legacy: bool = False, authors: tuple[str, ...] = (), new_name: str | None = None,
            vault_folder: str | None = None, workspace_id: str | None = None,
            progress: Callable[[str], None] | None = None) -> dict:
    state = normalized_root(state)
    with open_read_snapshot(state) as (installation, db):
        require_migration_ready(installation)
        source_collection = select_collection(local_installation_actor(db).collections, collection,
                                              library=installation.library, cwd=Path.cwd(), db=db)
    name = normalize_collection_name(new_name) if new_name is not None else None
    if vault_folder is not None:
        validate_vault_folder(vault_folder)
    options = [include_native, include_legacy, sorted(set(authors)), name]
    if vault_folder is not None:
        options.append(vault_folder)
    if not DIGEST.fullmatch(confirmed):
        raise ValueError("invalid server-transfer selection digest")
    explicit_workspace = workspace_id is not None
    if explicit_workspace:
        options.append(confirmed)
    selection = fingerprint(options)
    workspace_id = workspace_id if explicit_workspace else confirmed
    workspace = _workspace(state, workspace_id, create=True)
    plan_path = workspace / "selection.json"
    split = workspace / "split"
    bundle = workspace / "bundle"
    with _locked_workspace(workspace, record_use=True):
        if not os.path.lexists(plan_path):
            if name is None:
                raise ValueError("set an explicit collection name with --new-name")
            write_new(plan_path, json.dumps({"source_installation": installation.id,
                                            "source_collection": source_collection,
                                            "collection": str(uuid4()), "options": selection}).encode())
        plan = _read_plan(workspace)
        target = plan["collection"]
        if (plan["source_installation"], plan["source_collection"]) != (installation.id, source_collection):
            raise Conflict("server-transfer workspace belongs to a different source collection")
        if plan["options"] != selection:
            raise Conflict("server-transfer selection changed; preview again or retry the original command")
        if os.path.lexists(split):
            _private_directory(split)
            # A power loss between reserving the name and renaming the verified
            # tree can leave only our empty reservation.
            if not any(split.iterdir()):
                split.rmdir()
                fsync_dir(workspace)
        if not os.path.lexists(split):
            for partial_split in workspace.glob(".docsrc-split-*"):
                _private_directory(partial_split)
                shutil.rmtree(partial_split)
                fsync_dir(workspace)
            create_split(state, source_collection, split, confirmed=confirmed, include_native=include_native,
                         include_legacy=include_legacy, authors=authors, new_name=new_name,
                         progress=progress, server_collection=target, workspace=workspace_id, vault_folder=vault_folder)
        with open_installation(split / "state") as (sender, db):
            library = Library(sender, db)
            actor = local_collection_actor(db, target)
            display = collection_name(db, actor, target)["display_name"]
            if not os.path.lexists(bundle):
                if progress is not None:
                    progress("Preparing the verified server transfer bundle")
                transfer = plan_transfer(library, target)
                if not transfer["can_export"]:
                    raise Conflict("server transfer is blocked: " + "; ".join(transfer["blockers"]))
                partial = workspace / ".partial-bundle"
                if os.path.lexists(partial):
                    _private_directory(partial)
                    shutil.rmtree(partial)
                    fsync_dir(workspace)
                result = export_transfer(library, target, partial, transfer["snapshot_digest"])
                os.rename(partial, bundle)
                fsync_dir(workspace)
                transfer_id, status = result["transfer_id"], "ready"
            else:
                saved = _state(db, target)
                with _open_bundle(bundle) as (_, manifest):
                    if (saved is None or manifest["collection"] != target
                            or manifest["source_installation"] != sender.id
                            or manifest["transfer_id"] != saved["transfer_id"]
                            or manifest["snapshot_digest"] != saved["snapshot_digest"]):
                        raise IntegrityError("server-transfer bundle does not match the saved handoff")
                transfer_id, status = saved["transfer_id"], "retired" if saved["state"] == "retired" else "ready"
            return {"status": status, "collection": target, "display_name": display,
                    "storage_key": storage_key(db, target), "workspace": workspace_id,
                    "bundle": str(bundle), "transfer_id": transfer_id}


def commit(state: Path, workspace_id: str, handoff: dict) -> dict:
    state = normalized_root(state)
    with open_read_snapshot(state) as (installation, _):
        require_migration_ready(installation)
    workspace = _workspace(state, workspace_id)
    with _locked_workspace(workspace, record_use=True):
        plan = _read_plan(workspace)
        if plan["source_installation"] != installation.id:
            raise Conflict("server-transfer workspace belongs to a different installation")
        return _commit_workspace(workspace, plan["collection"], handoff)


def _commit_workspace(workspace: Path, collection: str, handoff: dict) -> dict:
    _private_directory(workspace / "split")
    with open_installation(workspace / "split" / "state") as (sender, db):
        return commit_transfer(Library(sender, db), collection, handoff)


def _ssh_json(destination: str, command: list[str], send: Callable[[BinaryIO], None]) -> dict:
    with tempfile.TemporaryFile() as reply:
        with subprocess.Popen(["ssh", "-T", "--", destination, shlex.join(command)],
                              stdin=subprocess.PIPE, stdout=reply) as process:
            assert process.stdin is not None
            try:
                with process.stdin as output:
                    send(output)
            except BrokenPipeError:
                pass  # Report the remote exit below, with its diagnostic on stderr.
            exit_code = process.wait()
            if exit_code == 127:
                raise CoreError("SSH could not find the remote Docsrc executable. Run 'command -v doc' in a terminal on the server, "
                                "then retry with --remote-doc and the absolute path it reports.")
            if exit_code:
                raise CoreError("SSH transfer step failed. Check the server error and retry this same command.")
        reply.seek(0)
        payload = reply.read(16385)
    try:
        result = json.loads(payload) if len(payload) <= 16384 else None
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise IntegrityError("invalid response from server transfer command")
    return result


class _BundleReader:
    def __init__(self, source: BinaryIO, advance: Callable[[int], None]) -> None:
        self.source = source
        self.advance = advance

    def read(self, size: int) -> bytes:
        data = self.source.read(size)
        self.advance(len(data))
        return data


def _send_bundle(bundle: Path, manifest: dict, output: BinaryIO,
                 copy_progress: Callable[[int, int], None] | None = None) -> None:
    total = (bundle / "manifest.json").stat().st_size + manifest["registry"]["size"]
    total += sum(entry["size"] for entry in manifest["files"])
    copied = 0

    def advance(size: int) -> None:
        nonlocal copied
        copied += size
        if copy_progress is not None and copied < total:
            copy_progress(copied, total)

    if copy_progress is not None:
        copy_progress(0, total)
    with tarfile.open(fileobj=output, mode="w|") as stream:
        for name in ("manifest.json", "registry.sqlite3", "library", "state",
                     *("state/" + path for path in manifest["stage_directories"]),
                     *(entry["root"] + "/" + entry["path"] for entry in manifest["files"])):
            path = bundle / name
            member = stream.gettarinfo(str(path), arcname=name)
            if member is not None and member.isdir():
                stream.addfile(member)
            elif member is not None and member.isreg():
                with path.open("rb") as source:
                    stream.addfile(member, _BundleReader(source, advance))
            else:
                raise IntegrityError("unexpected file type in the prepared transfer bundle")
    if copied != total:
        raise IntegrityError("prepared transfer bundle changed while sending")
    output.flush()
    if copy_progress is not None:
        copy_progress(copied, total)


def _bundle_member(member: tarfile.TarInfo, directory: str) -> tarfile.TarInfo:
    path = PurePosixPath(member.name)
    if (path.is_absolute() or path.as_posix() != member.name or ".." in path.parts
            or not path.parts or not (member.isreg() or member.isdir())
            or path.parts[0] not in {"library", "state", "manifest.json", "registry.sqlite3"}):
        raise IntegrityError("unexpected member in SSH transfer bundle")
    safe = tarfile.data_filter(member, directory)
    if safe is None:
        raise IntegrityError("unexpected member in SSH transfer bundle")
    return safe.replace(mode=0o700 if safe.isdir() else 0o600)


def receive(target: Path, stream: BinaryIO) -> dict:
    target = normalized_root(target)
    checked_dir(target.parent)
    with tempfile.TemporaryDirectory(prefix=".docsrc-receive-", dir=target.parent) as folder:
        try:
            with tarfile.open(fileobj=stream, mode="r|") as archive:
                archive.extractall(folder, filter=_bundle_member)
        except tarfile.TarError as exc:
            raise IntegrityError("SSH transfer bundle is incomplete or invalid") from exc
        return import_transfer(Path(folder), target)


def send(state: Path, workspace_id: str, destination: str, target: Path, *, remote_doc: str = "doc",
         progress: Callable[[str], None] | None = None,
         copy_progress: Callable[[int, int], None] | None = None) -> dict:
    if (not destination or destination.startswith("-") or not destination.isascii()
            or any(char.isspace() or not char.isprintable() for char in destination)):
        raise ValueError("use an SSH host or user@host from your SSH configuration")
    if not target.is_absolute():
        raise ValueError("use an absolute path for the new server installation root")
    state = normalized_root(state)
    with open_read_snapshot(state) as (installation, _):
        require_migration_ready(installation)
    workspace = _workspace(state, workspace_id)
    with _locked_workspace(workspace, record_use=True):
        plan = _read_plan(workspace)
        if plan["source_installation"] != installation.id:
            raise Conflict("server-transfer workspace belongs to a different installation")
        binding = {"destination": destination, "target": str(target)}
        handoff_path = workspace / "ssh-handoff.json"
        if not os.path.lexists(handoff_path):
            bundle = workspace / "bundle"
            if progress is not None:
                progress("Verifying the bundle before SSH copy")
            with _open_bundle(bundle) as (_, manifest):
                if manifest["collection"] != plan["collection"]:
                    raise IntegrityError("server-transfer bundle does not match the workspace collection")
                if progress is not None:
                    progress("Copying the verified bundle over SSH")

                def upload(output: BinaryIO) -> None:
                    if not os.path.lexists(workspace / _SSH_STARTED):
                        write_new(workspace / _SSH_STARTED, b"")
                    _send_bundle(bundle, manifest, output, copy_progress)
                    if progress is not None:
                        progress("Waiting for server import")

                incoming = _ssh_json(destination, [remote_doc, "transfer", "receive-split", str(target)],
                                     upload)
            handoff = incoming.get("handoff")
            # Verify the receipt against the frozen copy before making it the
            # retry checkpoint. Retirement can safely replay after a lost reply.
            with open_read_snapshot(workspace / "split" / "state") as (_, db):
                saved = _state(db, plan["collection"])
                if saved is None:
                    raise IntegrityError("server-transfer workspace has no frozen handoff")
                _matching_handoff(saved, handoff)
            write_new(handoff_path, json.dumps({"target": binding, "handoff": handoff}).encode())

        saved_handoff = json.loads(read_regular(handoff_path, 16384))
        if saved_handoff["target"] != binding:
            raise Conflict("this workspace is already bound to a different SSH destination or server path")
        approval = _commit_workspace(workspace, plan["collection"], saved_handoff["handoff"])
        if progress is not None:
            progress("Activating the new server collection")
        result = _ssh_json(destination, [remote_doc, "--installation", str(target / "state"),
                                       "transfer", "activate", "-"],
                           lambda output: output.write(json.dumps(approval).encode()))
        if result != {"status": "active", "transfer_id": approval["transfer_id"]}:
            raise IntegrityError("server did not confirm activation of this transfer")
        if not os.path.lexists(workspace / _ACTIVATION_CONFIRMED):
            write_new(workspace / _ACTIVATION_CONFIRMED, b"")
        return {**result, "collection": plan["collection"], "state": str(target / "state"),
                "library": str(target / "library")}
