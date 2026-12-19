#!/usr/bin/env python3
"""One-off UUID split cutover for a Docsrc feed already published to Git."""

import argparse
import json
import os
from pathlib import Path
import runpy
import sys


ADAPTER = Path(__file__).resolve().parents[1] / "clients/git-delivery/consume.py"
MAX_HEADER = 1024**2


def tree_entries(repo, head, prefix):
    entries = {}
    for entry in repo.git("ls-tree", "-r", "-z", head, "--", prefix).split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            mode, kind, _ = metadata.split()
            entries[path.decode("utf-8")] = (mode, kind)
    return entries


def read_blob(repo, head, path, limit):
    ref = f"{head}:{path}"
    if int(repo.git("cat-file", "-s", ref)) > limit:
        raise ValueError(f"Git blob exceeds the expected size: {path}")
    return repo.git("show", ref)


def verify_existing(adapter, client, repo, head, lease, entries, previous_collection):
    """Allow only the exact collection rekey and independently verified bytes."""
    event = lease["event"]
    prefix = f"events/{event['id']}/"
    header_path = prefix + "event.json"
    regular_blob = (b"100644", b"blob")
    if entries.get(header_path) != regular_blob:
        raise ValueError("Git event header is missing or is not a regular file")
    original_bytes = read_blob(repo, head, header_path, MAX_HEADER)
    original = json.loads(original_bytes)
    canonical, digest = adapter["canonical"], adapter["digest"]
    if not isinstance(original, dict):
        raise ValueError("invalid Git event header")
    old_header = {key: value for key, value in original.items() if key != "event_digest"}
    current_header = {key: value for key, value in event.items() if key != "event_digest"}
    if (canonical(original) != original_bytes or digest(canonical(old_header)) != original.get("event_digest")
            or old_header.get("collection") != previous_collection):
        raise ValueError("Git event does not have a verified header from the previous collection")
    if old_header.get("manifest_digest") != current_header.get("manifest_digest"):
        raise ValueError("artifact manifest differs from the Git copy")
    if canonical({**old_header, "collection": client.collection}) != canonical(current_header):
        raise ValueError("event differs beyond the collection rekey")

    # Use the normal client to verify the current header, manifest, and every
    # downloaded artifact before comparing them with the pinned Git commit.
    files = client.artifacts(lease)
    if set(entries) != {prefix + name for name in files}:
        raise ValueError("Git event has a different set of files")
    for name, data in files.items():
        if name == "event.json":
            continue
        path = prefix + name
        if entries[path] != regular_blob or read_blob(repo, head, path, len(data)) != data:
            raise ValueError(f"Git file differs: {name}")
    if event["kind"] != "accepted" and repo.paths(head, f"events/{event['accepted_event_id']}/"):
        raise ValueError("Git still contains the version this event revokes")


def reconcile(adapter, client, repo, previous_collection):
    head = repo.fetch()
    count = 0
    while True:
        lease = client.pull()
        event = lease["event"]
        if event is None:
            reason = "subscription is paused" if lease.get("paused") else "no event is due"
            print(f"Stopped: {reason}. Acknowledged {count}.")
            return 0
        event_id = event.get("id")
        if not isinstance(event_id, str) or not adapter["HEX"].fullmatch(event_id):
            raise ValueError("invalid queued event ID")
        entries = tree_entries(repo, head, f"events/{event_id}/")
        if not entries:
            print(f"Stopped before new event {event_id}. Acknowledged {count}.")
            return 0
        try:
            verify_existing(adapter, client, repo, head, lease, entries, previous_collection)
        except (ValueError, RuntimeError, KeyError, TypeError) as exc:
            print(f"Stopped at event {event_id}: {exc}. Acknowledged {count}.", file=sys.stderr)
            return 1
        client.ack(lease)
        count += 1
        print(f"Acknowledged existing event {event_id}.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docsrc", required=True)
    parser.add_argument("--installation", required=True)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--subscription", required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--remote", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--previous-collection", default="reference")
    args = parser.parse_args()
    if args.previous_collection == args.collection:
        parser.error("previous and current collections must differ")
    try:
        adapter = runpy.run_path(str(ADAPTER))
        client = adapter["Client"](args.docsrc, args.installation, args.collection, args.subscription,
                                   os.environ.get("DOCSRC_CONSUMER_TOKEN"))
        repo = adapter["Repository"](args.repo, args.remote, args.branch)
        return reconcile(adapter, client, repo, args.previous_collection)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
