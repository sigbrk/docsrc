#!/usr/bin/env python3
"""Mark legacy tag assignments as automated on current, active documents."""

import argparse
from collections import Counter
import json
from pathlib import Path

from docsrc.core.collections import local_collection_actor
from docsrc.core.commands import CoreError
from docsrc.core.installation import open_installation
from docsrc.core.library import Library
from docsrc.core.metadata import normalize_user_tag
from docsrc.core.models import DocumentMetadata


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installation", type=Path, required=True)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--tag", action="append", default=[],
                        help="Limit the change to this exact tag. Repeat for multiple tags. Default is all manual tags.")
    parser.add_argument("--apply", action="store_true", help="Write the changes. Omit to preview.")
    args = parser.parse_args()
    selected = {normalize_user_tag(tag) for tag in args.tag}
    if "" in selected:
        parser.error("each --tag must name a tag")

    try:
        with open_installation(args.installation) as (installation, db):
            actor = local_collection_actor(db, args.collection)
            actor.require(args.collection, save=True)
            if args.apply:
                Library(installation, db).require_promotion_fence(args.collection)
            changed = Counter()
            updates = []
            rows = db.execute("""SELECT v.id,v.metadata FROM documents d JOIN versions v ON v.id=d.current_version_id
                WHERE d.collection=? AND d.visibility='active'""", (args.collection,))
            for row in rows:
                metadata = DocumentMetadata(**json.loads(row["metadata"]))
                old = set(metadata.automated_tags)
                additions = {tag for tag in metadata.tags if tag not in old and (not selected or tag in selected)}
                if additions:
                    changed.update(additions)
                    updates.append((json.dumps([tag for tag in metadata.tags if tag in old or tag in additions]), row["id"]))
            if args.apply:
                with db:
                    db.executemany("UPDATE versions SET metadata=json_set(metadata,'$.automated_tags',json(?)) WHERE id=?", updates)
    except (CoreError, OSError, ValueError) as exc:
        parser.exit(1, f"Docsrc: {exc}\n")

    print(json.dumps({"mode":"applied" if args.apply else "preview",
        "collection":args.collection,"documents":len(updates),"assignments":sum(changed.values()),
        "tags":dict(sorted(changed.items()))}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
