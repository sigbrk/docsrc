"""Deterministic collection and author topic dossiers from verified source versions.

No model calls, generated-source admission or consumer notifications. Pages
belong to the existing author-view manifest, not the accepted artifact registry.
"""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import PurePosixPath

from docsrc.acquisition.render import markdown_text
from docsrc.export.corpus import sx_line
from .collections import local_collection_actor, storage_key
from .commands import CoreError, IntegrityError
from .links import relative_wikilink
from .semantic_registry import SemanticRegistry
from .semantic_notes import visible_path

MAX_SOURCES = 10000
MAX_MEMBERSHIPS = 100000
MAX_PAGES = 10000
MAX_BYTES = 128 * 1024 * 1024


def collection_root(collection: str) -> PurePosixPath:
    return PurePosixPath(collection) / "views" / "topics"


def is_topic_page(collection: str, value: str) -> bool:
    from .author_views import author_directory
    p = PurePosixPath(value)
    directory = author_directory(collection,p)
    return (p.as_posix() == value and not p.is_absolute() and ".." not in p.parts
            and "\\" not in value and p.suffix == ".md"
            and (p.parent == collection_root(collection)
                 or (directory is not None and p.parent == directory / "topics")))


def document_marker(document_id: str) -> bytes:
    return ("<!-- docsrc-source: " + document_id + " ").encode("ascii")


def _name(topic) -> str:
    # Readable prefix plus full stable ID; no case/slug collision and no
    # arbitrary model-generated characters can become a path component.
    return topic.path.replace("/", "--")[:64].rstrip("-") + "-" + topic.id + ".md"


def _header(title: str, *, topic=None, author: str | None = None) -> str:
    fields = {"generated_by": "docsrc-topic-views"}
    if topic is not None:
        fields.update(docsrc_topic_id=topic.id, docsrc_topic_path=topic.path)
    if author is not None:
        fields["author_key"] = author
    return ("---\n" + "".join(f"{k}: {json.dumps(v,ensure_ascii=True)}\n" for k,v in fields.items())
            + "---\n\n# " + markdown_text(sx_line(title)) + "\n\n<!-- Generated; do not edit. -->\n\n")


def render(library, collection: str, folders: dict[str,str] | None = None) -> dict[str, bytes]:
    """Build linked summary views, verifying each included version exactly once.

    Parent topics include all descendant memberships; the same source appears
    only once in each dossier. Both collection and exact-author views use the
    registry's current author/catalog projection and canonical visible path.
    """
    from .author_views import author_folders, _prefix
    folder_key = storage_key(library.db, collection)
    folders=author_folders(library,collection) if folders is None else folders
    actor = local_collection_actor(library.db, collection)
    revision, taxonomy = SemanticRegistry(library.db).taxonomy(actor, collection)
    if not revision or not taxonomy.by_id:
        return {}
    # One row per active classified source; no repeated source body in the
    # projection. Incomplete section-only results are not document summaries.
    rows = library.db.execute("""SELECT s.id AS document_id,v.id AS version_id,
        v.metadata,c.date_key,CASE WHEN sc.version_id=v.id THEN sc.summary
            ELSE 'Document changed. Reindex recommended.' END AS summary,a.path AS accepted_path,a.sha256 AS markdown_sha256
        FROM semantic_classifications sc JOIN documents s
        ON (s.collection,s.id)=(sc.collection,sc.document_id)
        JOIN versions v ON v.id=s.current_version_id
        JOIN library_catalog c ON c.document_id=s.id AND c.version_id=v.id
        JOIN artifacts a ON a.version_id=v.id AND a.role='markdown'
        WHERE sc.collection=? AND s.visibility='active'
        AND EXISTS (SELECT 1 FROM semantic_topic_assignments t
                    WHERE (t.collection,t.document_id)=(sc.collection,sc.document_id))
        ORDER BY c.date_key='',c.date_key,s.id LIMIT ?""",(collection,MAX_SOURCES+1)).fetchall()
    if len(rows)>MAX_SOURCES:
        raise CoreError("topic views exceed source budget")
    by_source = {r["document_id"]:dict(r) for r in rows}
    assignments: dict[str,set[str]] = defaultdict(set)
    assignment_count=0
    for r in library.db.execute("""SELECT a.document_id,a.topic_id FROM semantic_topic_assignments a
        JOIN semantic_classifications sc ON (sc.collection,sc.document_id)=(a.collection,a.document_id)
        JOIN documents s ON (s.collection,s.id)=(sc.collection,sc.document_id)
        WHERE a.collection=? AND s.visibility='active' ORDER BY a.document_id,a.topic_id LIMIT ?""",
        (collection,MAX_MEMBERSHIPS+1)):
        assignment_count+=1
        if assignment_count>MAX_MEMBERSHIPS:
            raise CoreError("topic views exceed membership budget")
        if r["document_id"] not in by_source:
            raise IntegrityError("topic membership lacks a current catalog source")
        topic=taxonomy.by_id.get(r["topic_id"])
        if topic is None:
            raise IntegrityError("topic membership lacks taxonomy definition")
        parts=topic.path.split("/")
        for n in range(1,len(parts)+1):
            assignments[r["document_id"]].add(taxonomy.by_path["/".join(parts[:n])].id)
        if len(assignments[r["document_id"]])>len(taxonomy.by_id):
            raise IntegrityError("invalid topic hierarchy")
    authors: dict[str,dict[str,str]] = defaultdict(dict)
    for row in library.db.execute("""SELECT u.document_id,u.author_key,u.display
        FROM library_authors u JOIN semantic_classifications sc ON sc.document_id=u.document_id
        JOIN documents s ON (s.collection,s.id)=(sc.collection,sc.document_id)
        WHERE sc.collection=? AND s.visibility='active' ORDER BY u.document_id,u.author_key""",(collection,)):
        if row["document_id"] in by_source:
            authors[row["document_id"]][row["author_key"]]=row["display"]
    groups: dict[tuple[str | None,str],list[dict]] = defaultdict(list)
    displays={}
    memberships=0
    for document_id,row in by_source.items():
        if not assignments[document_id]:
            raise IntegrityError("missing topic membership")
        library.read_markdown(actor,document_id,collection,version_id=row["version_id"])
        row["path"]=visible_path(library,collection,document_id,row["version_id"],row["accepted_path"])
        row["title"]=sx_line(json.loads(row["metadata"])["title"])
        for key in authors[document_id]:
            label=authors[document_id][key]
            displays[key]=min(displays.get(key,label),label)
        for tid in sorted(assignments[document_id]):
            for key in (None,*authors[document_id]):
                groups[(key,tid)].append(row)
                memberships+=1
                if memberships>MAX_MEMBERSHIPS or len(groups)>MAX_PAGES:
                    raise CoreError("topic views exceed membership or page budget")
    pages={}
    total_bytes=0

    def add(path: str, data: str) -> None:
        nonlocal total_bytes
        value=data.encode("utf-8")
        total_bytes+=len(value)
        if path in pages:
            raise IntegrityError("duplicate topic view path")
        if len(pages)>=MAX_PAGES or total_bytes>MAX_BYTES:
            raise CoreError("topic views exceed output budget")
        pages[path]=value

    def folder(key: str | None) -> PurePosixPath:
        return (collection_root(folder_key) if key is None else
                _prefix(folder_key)/folders[key]/"topics")

    from .semantic_dossiers import cache_rows,render_cached,topic_digest
    caches=cache_rows(library.db,collection)
    per_scope: dict[str | None,list[tuple[object,str,int]]] = defaultdict(list)
    for (key,tid),members in sorted(groups.items(),key=lambda pair:(pair[0][0] is not None,pair[0][0] or "",taxonomy.by_id[pair[0][1]].path)):
        topic=taxonomy.by_id[tid]
        path=(folder(key)/_name(topic)).as_posix()
        title=topic.label if key is None else topic.label+" — "+displays[key]
        lines=[_header(title,topic=topic,author=key),
               "**Topic:** "+markdown_text(topic.tag),
               markdown_text(topic.description),
               f"**Sources:** {len(members)} (including descendant topics)",
               "Document summaries are generated semantic metadata, not primary evidence. Follow the source links for verification."]
        cached=caches.get((key or "",tid))
        lines.extend(render_cached(library.db,cached,topic_digest(taxonomy,tid) if cached else "",members,path))
        lines.append("## Sources")
        for row in members:
            lines.extend([
                "<!-- docsrc-source: "+row["document_id"]+" "+row["version_id"]+" -->",
                "### "+(row["date_key"] or "Unknown date")+" — "+markdown_text(row["title"]),
                relative_wikilink(row["path"],path,"Original source")+" · Version "+row["version_id"],
                markdown_text(row["summary"]),
            ])
        add(path,"\n\n".join(lines).rstrip()+"\n")
        per_scope[key].append((topic,path,len(members)))

    # Collection index also provides navigation to author topic indexes.
    # No empty author folders or topic files for unassigned topics.
    for key in [None,*sorted(displays)]:
        items=per_scope.get(key,[])
        if key is not None and not items:
            continue
        path=(folder(key)/"index.md").as_posix()
        title="Topics" if key is None else "Topics — "+displays[key]
        lines=[_header(title,author=key),f"**Topics with sources:** {len(items)}"]
        for topic,target,count in items:
            lines.append("- "+relative_wikilink(target,path,topic.label)+" — "+str(count)+" sources")
        if key is None and displays:
            lines.extend(["","## Author topics"])
            for author in sorted(displays):
                if per_scope.get(author):
                    lines.append("- "+relative_wikilink((folder(author)/"index.md").as_posix(),path,displays[author]))
        elif key is not None:
            lines.extend(["",relative_wikilink((collection_root(folder_key)/"index.md").as_posix(),path,"All collection topics")])
        add(path,"\n".join(lines).rstrip()+"\n")
    return pages
