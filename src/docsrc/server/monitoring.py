"""Bounded single-author configuration envelope."""
from pydantic import BaseModel, ConfigDict, Field, JsonValue


class AuthorEdit(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    generation: str|None=Field(pattern=r"^[a-f0-9]{32}$")
    revision: int|None=Field(ge=1)
    account: dict[str,JsonValue]=Field(max_length=24)
