"""Bounded read-only research API shared by the dashboard and remote CLI."""
from __future__ import annotations

from dataclasses import asdict
import json

from pydantic import BaseModel, ConfigDict, Field

from docsrc.core.catalog import Catalog, Selection
from docsrc.core.commands import Actor, CoreError
from docsrc.export.service import ExportOptions, prepare_export

SCHEMA = "DocsrcResearch/v1"
MAX_TOKENS = 1000000
MAX_REPLY_BYTES = 32 * 1024 * 1024


class ResearchSelection(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True)
    author: list[str] = Field(default_factory=list,max_length=32)
    tags: list[str] = Field(default_factory=list,max_length=32)
    kind: list[str] = Field(default_factory=list,max_length=32)
    since: str | None = Field(default=None,max_length=10)
    until: str | None = Field(default=None,max_length=10)
    topics: list[str] = Field(default_factory=list,max_length=32)
    query: str | None = Field(default=None,max_length=4096)

    def selection(self) -> Selection:
        return Selection(tuple(self.author),tuple(self.tags),tuple(self.kind),self.since,self.until,tuple(self.topics))


class ResearchSearch(ResearchSelection):
    limit: int = Field(default=50,ge=1,le=100)
    offset: int = Field(default=0,ge=0,le=1000000)


class ResearchExport(ResearchSelection):
    timeline: bool = False
    tokens: int = Field(default=MAX_TOKENS,ge=100,le=MAX_TOKENS)
    raw: bool = False
    no_citations: bool = False


def capabilities(library, actor: Actor) -> dict:
    return {"schema":SCHEMA,"read_only":True,"destinations":sorted(actor.collections),
            "installation_id":library.installation.id,"principal_id":actor.id,
            "limits":{"tokens":MAX_TOKENS,"reply_bytes":MAX_REPLY_BYTES}}


def response(library, actor: Actor, collection: str, model: ResearchSearch | ResearchExport) -> bytes:
    actor.require(collection)
    if isinstance(model,ResearchSearch):
        result=Catalog(library).search(actor,model.selection(),collection,query=model.query,
                                       limit=model.limit,offset=model.offset,include_source_priority=actor.can_manage_identity)
    else:
        # Remote callers cannot establish/advance checkpoints, request
        # server-side output paths, or perform any other registry writes.
        value,update=prepare_export(library,actor,ExportOptions(selection=model.selection(),
            timeline=model.timeline,query=model.query,tokens=model.tokens,raw=model.raw,
            no_citations=model.no_citations),collection)
        if update is not None:
            raise CoreError("unexpected research export mutation")
        result=asdict(value)
    data=json.dumps({"schema":SCHEMA,"installation_id":library.installation.id,"principal_id":actor.id,
                     "collection":collection,"result":result},ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()
    if len(data)>MAX_REPLY_BYTES:
        raise CoreError("research response exceeds byte budget; narrow selection or token limit")
    return data
