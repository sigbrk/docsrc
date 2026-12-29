"""Bounded single-author configuration envelope."""
from pydantic import BaseModel, ConfigDict, Field, JsonValue


class AuthorEdit(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    generation: str|None=Field(pattern=r"^[a-f0-9]{32}$")
    revision: int|None=Field(ge=1)
    # The route bounds request bytes. The connector validates the complete
    # account schema, including unknown keys, after checking the revision.
    account: dict[str,JsonValue]


class ChannelMonitoring(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    locator: str=Field(min_length=1,max_length=2048)
    edit: AuthorEdit | None
