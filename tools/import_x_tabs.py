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

from docsrc.acquisition.firefox_tweet import QuoteText, SuppliedTweet, ThreadPost, VisiblePost
from docsrc.acquisition.tweet import tweet
from docsrc.core.models import Artifact, DocumentPacket, fingerprint

STATUS = re.compile(r"https://(?:www\.)?x\.com/(\w{1,15})/status/([0-9]+)(?:[/?#].*)?", re.ASCII)


class TabCapture(SuppliedTweet):
    def nodes(self, locator: str) -> list[dict]:
        # DOM order alone doesn't prove a direct reply relationship.
        return [p.node(locator if p is self else p.permalink()) for p in self.posts()]


def fields(raw: dict, *, compact: bool = False) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("expected post object")
    for field in ("url", "author", "text", "timestamp"):
        if raw.get(field) is not None and not isinstance(raw[field], str):
            raise ValueError(f"invalid {field}")
    match = STATUS.fullmatch(raw.get("url") or "")
    handle = (raw.get("author") or "").removeprefix("@")
    if match:
        if handle and handle.lower() != match[1].lower():
            raise ValueError("author and URL disagree")
        handle = match[1]
    if not handle or not (raw.get("text") or "").strip():
        raise ValueError("missing author or captured text")
    values = dict(handle=handle, status_id=match[2] if match else None, text=raw["text"])
    if match and raw.get("timestamp"):
        values.update(published_at=raw["timestamp"], attachments=[])
    elif not compact:
        raise ValueError("missing status permalink or publication timestamp")
    return values


def post(raw: dict, observed: datetime) -> ThreadPost:
    values = fields(raw)
    quotes = []
    q = raw.get("quoted")
    while q is not None:
        data = fields(q, compact=True)
        quotes.append(VisiblePost(**data) if "published_at" in data else QuoteText(**data))
        q = q.get("quoted")
    item = ThreadPost(**values, quote=quotes[0] if quotes else None, nested_quotes=quotes[1:])
    # Validate each independent observation, including nested quote chronology.
    single = SuppliedTweet(**item.model_dump(), privacy="uncertain")
    single.validate_focal(single.permalink(), observed)
    return item


def packet(row: dict) -> DocumentPacket:
    now = datetime.now(timezone.utc)
    focal = post(row, now)
    seen = {focal.status_id}

    def context(key: str) -> list[ThreadPost]:
        group = row.get(key, [])
        if not isinstance(group, list):
            raise ValueError(f"{key}: expected array")
        result = []
        for raw in group:
            item = post(raw, now)
            if item.handle.lower() != focal.handle.lower() or item.status_id in seen:
                raise ValueError(f"{key}: duplicate status or mismatched author")
            seen.add(item.status_id)
            result.append(item)
        return result

    supplied = TabCapture(**focal.model_dump(), privacy="uncertain",
                          parents=context("previous"), replies=context("replies"))
    if sum(len(p.text.encode()) for item in supplied.posts()
           for p in (item, *item.quotes())) > 1048576:
        raise ValueError("thread exceeds text budget")
    result = tweet(supplied.permalink(), supplied=supplied, include_thread=False,
                   media_mode="none", supplied_quote_links=False)
    data = json.dumps(row, ensure_ascii=False, sort_keys=True).encode()
    original = Artifact("original", f"{focal.status_id}.json", "application/json", data)
    return replace(result, assets=(*result.assets, original))


def self_test() -> None:
    def sample(sid: int, text: str) -> dict:
        return {"url": f"https://x.com/example/status/{sid}?s=20", "author": "@example",
                "timestamp": "2024-01-01T12:00:00Z", "text": text}

    row = dict(sample(123, "Main post"), previous=[sample(122, "Earlier post")],
               replies=[dict(sample(124, "Later post"), quoted={"author": "@other", "text": "Embedded"})],
               quoted=sample(101, "Full quote"))
    item = packet(row)
    body = item.markdown.decode()
    assert body.index("Earlier post") < body.index("Main post") < body.index("Later post")
    assert "Full quote" in body and "Embedded" in body and "Following ·" not in body
    assert item.identity.namespace == "tweet_status" and item.identity.external_id == "123"
    assert item.metadata.title == packet(sample(123, "Main post")).metadata.title
    assets = {a.name: json.loads(a.data) for a in item.assets}
    assert assets["123.json"] == row and "identity.json" in assets
    posts = assets["observation.json"]["thread"]["posts"]
    assert [p["id"] for p in posts] == ["122", "123", "124"]
    assert all(p["reply_to"] is None for p in posts)
    print("Native tweet packet test passed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, nargs="?")
    parser.add_argument("--collection")
    parser.add_argument("--installation", type=Path)
    parser.add_argument("--overwrite-id", metavar="STATUS_ID",
                        help="Only revise this existing focal tweet, ignoring all other captures")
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
    target = args.overwrite_id
    if target is not None and not re.fullmatch(r"[0-9]{1,25}", target):
        parser.error("--overwrite-id requires one numeric status ID")
    packets = {}
    for i, row in enumerate(rows, 1):
        if target is not None:
            url = row.get("url") if isinstance(row, dict) else None
            match = STATUS.fullmatch(url) if isinstance(url, str) else None
            if not match or match[2] != target:
                continue
        try:
            item = packet(row)
        except ValueError as exc:
            parser.error(f"post {i}: {exc}")
        sid = item.identity.external_id
        if sid in packets and packets[sid].assets[-1].data != item.assets[-1].data:
            parser.error(f"post {i}: conflicting captures for status {sid}")
        packets[sid] = item
    if target is not None and target not in packets:
        parser.error("no focal post with that ID in input")
    print(f"{len(rows)} captures, {len(packets)} distinct tweet statuses")
    if not args.apply:
        for item in packets.values():
            print(item.identity.namespace, item.metadata.title, item.metadata.source_url, item.markdown.decode(), sep="\n")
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
            existing = library._document(args.collection, item.identity)
            if target is None and existing is not None:
                print("Skipped existing tweet", key)
                continue
            rid = "xtabs-" + fingerprint([args.collection, key])
            if target is not None:
                if (existing is None or existing["namespace"] != "tweet_status"
                        or existing["external_id"] != target or existing["visibility"] != "active"):
                    parser.error("overwrite requires an existing active tweet with that exact ID")
                rid = "xtabs-revise-" + fingerprint([args.collection, key, existing["current_version_id"],
                                                     item.assets[-1].digest])
            request = IntakeRequest(rid, args.collection, AdmissionPolicy.AUTO_SAVE, item)
            receipt = library.save(actor, request, delivery_enabled=False, replace_status_id=target)
            if target and library._document(args.collection, item.identity)["current_version_id"] != receipt.version_id:
                parser.error("this capture is already in version history; current version unchanged")
            print(receipt.status, receipt.markdown_path, flush=True)


if __name__ == "__main__":
    main()
