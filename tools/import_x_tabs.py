"""Import Firefox threadTweets JSON offline. Preview first, then stop doc serve,
back up state + library, and repeat with --apply. No X requests or forwarding.
Run from repo: uv run --locked python tools/import_x_tabs.py FILE --collection ID
Use --self-test for a synthetic packet test without opening the installation.
"""
import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re

from docsrc.acquisition.render import markdown_text
from docsrc.acquisition.supplied import snapshot_packet
from docsrc.core.models import Artifact, DocumentMetadata, DocumentPacket, Provenance, fingerprint

STATUS = re.compile(r"https://(?:www\.)?x\.com/(\w{1,15})/status/([0-9]+)(?:[/?#].*)?", re.ASCII)


def packet(row: dict) -> DocumentPacket:
    def render(post: dict, label: str) -> str:
        if not isinstance(post, dict):
            raise ValueError(f"{label}: expected object")
        for key in ("author", "url", "timestamp", "text"):
            if post.get(key) is not None and not isinstance(post[key], str):
                raise ValueError(f"{label}: invalid {key}")
        stamp = post.get("timestamp")
        if stamp and datetime.fromisoformat(stamp).tzinfo is None:
            raise ValueError(f"{label}: timestamp missing timezone")
        author = post.get("author") or "Unknown author"
        url = post.get("url") or ""
        heading = " · ".join(markdown_text(v) for v in (label, author, stamp) if v)
        if url:
            m = STATUS.fullmatch(url)
            heading += (" · <https://x.com/%s/status/%s>" % m.groups()
                        if m else " · " + markdown_text(url))
        body = markdown_text(post.get("text") or "[No text captured]")
        result = f"**{heading}**\n\n{body}"
        if post.get("quoted") is not None:
            quote = render(post["quoted"], "Quote")
            result += "\n\n" + "\n".join("> " + line for line in quote.splitlines())
        return result

    if not isinstance(row, dict) or not isinstance(row.get("url"), str):
        raise ValueError("expected a post with a URL")
    match = STATUS.fullmatch(row["url"])
    if not match:
        raise ValueError("invalid focal X status URL")
    handle, sid = match.groups()
    author = "@" + handle
    if row.get("author") and str(row["author"]).lower() != author.lower():
        raise ValueError("focal author and URL disagree")
    sections = []
    for key, label in (("previous", "Earlier"), ("focal", "Post"), ("replies", "Following")):
        items = [dict(row, author=author)] if key == "focal" else row.get(key, [])
        if not isinstance(items, list):
            raise ValueError(f"{key}: expected array")
        sections.extend(render(p, label) for p in items)
    url = f"https://x.com/{handle}/status/{sid}"
    meta = DocumentMetadata(f"{author} — X post {sid}", url, (author,), row.get("timestamp") or None)
    data = json.dumps(row, ensure_ascii=False, sort_keys=True).encode()
    original = Artifact("original", f"{sid}.json", "application/json", data)
    base = snapshot_packet(meta, "visible_post", original,
                           Provenance("firefox-x-tabs", datetime.now(timezone.utc)))
    return replace(base, markdown=("\n\n---\n\n".join(sections) + "\n").encode())


def self_test() -> None:
    post = {"url": "https://x.com/example/status/123?s=20", "author": "@example",
            "timestamp": "2026-01-01T12:00:00Z", "text": "main"}
    row = dict(post, previous=[{"text": "first"}], replies=[
        {"text": "last", "quoted": {"author": "@other", "text": "<test>"}}],
        quoted={"author": None, "text": "embedded", "timestamp": None})
    item = packet(row)
    body = item.markdown.decode()
    assert body.index("first") < body.index("main") < body.index("embedded") < body.index("last")
    assert "> **Quote · @other" in body and r"\<test\>" in body
    assert json.loads(item.assets[0].data) == row
    assert item.metadata.published_at == post["timestamp"]
    assert item.identity.namespace == "browser_snapshot" and item.coverage == "partial"
    assert item.identity == packet(row).identity
    assert item.identity != packet(dict(row, text="changed")).identity
    print("Packet test passed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, nargs="?")
    parser.add_argument("--collection")
    parser.add_argument("--installation", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not args.file or not args.collection:
        parser.error("provide FILE and --collection ID")
    rows = json.loads(args.file.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list) or not rows:
        parser.error("expected a nonempty threadTweets JSON array")
    packets = {}
    for i, row in enumerate(rows, 1):
        try:
            item = packet(row)
        except ValueError as exc:
            parser.error(f"post {i}: {exc}")
        packets[item.identity.external_id] = item
    print(f"{len(rows)} captures, {len(packets)} distinct snapshots")
    if not args.apply:
        for item in packets.values():
            print(item.metadata.source_url, item.markdown.decode(), sep="\n")
        return

    from docsrc.core.collections import local_collection_actor
    from docsrc.core.commands import IntakeRequest
    from docsrc.core.installation import default_state, open_installation
    from docsrc.core.library import Library
    from docsrc.core.models import AdmissionPolicy

    with open_installation(args.installation or default_state()) as (installation, db):
        actor = local_collection_actor(db, args.collection)
        library = Library(installation, db)
        for key, item in packets.items():
            rid = "xtabs-" + fingerprint([args.collection, key])
            request = IntakeRequest(rid, args.collection, AdmissionPolicy.AUTO_SAVE, item)
            receipt = library.save(actor, request, delivery_enabled=False)
            print(receipt.status, receipt.markdown_path, flush=True)


if __name__ == "__main__":
    main()
