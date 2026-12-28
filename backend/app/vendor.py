"""Trusted, operator-installed extensions. Only declarative rules reach chat clients."""

import importlib.util
import os
import re
import sys
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

Platform = Literal["web", "desktop", "android", "ios", "mobile"]
Rows = list[dict[str, Any]]
Parameter = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Value = Annotated[str, Field(pattern=r"^[A-Za-z0-9._~-]{1,128}$")]


class LinkRule(BaseModel):
    host: str = Field(max_length=253, pattern=r"^[a-z0-9.-]+$")
    paths: list[str] = Field(default_factory=list)
    parameters: dict[Parameter, Value] = Field(default_factory=dict)
    replacement_host: str | None = None
    redirect_template: str | None = None
    kind: Literal["direct", "redirect"] = "direct"
    payout_rank: int = Field(default=0, ge=0)
    priority: int = Field(default=100, ge=0, le=999)
    attribution: list[Parameter] = Field(default_factory=list)
    # Groups the rules of one program for administration counts. Never sent to clients.
    program: str = Field(default="", exclude=True)

    @model_validator(mode="before")
    @classmethod
    def legacy_parameter(cls, data: Any) -> Any:
        if isinstance(data, dict) and "parameter" in data and "parameters" not in data:
            return {**data, "parameters": {data["parameter"]: data.get("value")}}
        return data


@dataclass(frozen=True)
class Extension:
    title: str
    description: str
    # A pane edits a collection of records. Supported controls: text and checkbox.
    fields: list[dict[str, str]]
    validate: Callable[[Rows], Rows]
    link_rules: Callable[[Rows, Platform], list[LinkRule]] | None = None
    admin_router: APIRouter | None = None
    actions: tuple[tuple[str, str], ...] = ()
    # Catalogs can expose editor options, merge partial updates and refresh in the API.
    editor: Callable[[Rows], dict[str, Any]] | None = None
    merge: Callable[[Rows, Rows], Rows] | None = None
    worker: Callable[[async_sessionmaker[AsyncSession], str], Coroutine[Any, Any, None]] | None = (
        None
    )
    # Rules approved for signed-out public pages on the given publishing hostname.
    # Approval for chat (link_rules) must not be treated as approval here.
    public_link_rules: Callable[[Rows, str], list[LinkRule]] | None = None


def load_extensions(directory: Path) -> dict[str, Extension]:
    extensions = {}
    for path in sorted(directory.glob("*/extension.py")):
        key = path.parent.name
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", key):
            raise ValueError(f"Invalid vendor extension name: {key}")
        spec = importlib.util.spec_from_file_location(
            f"kaede_vendor_{key}", path, submodule_search_locations=[str(path.parent)]
        )
        if not spec or not spec.loader:
            raise RuntimeError(f"Cannot load vendor extension {key}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        if not isinstance(module.extension, Extension):
            raise TypeError(f"Invalid vendor extension {key}")
        extensions[key] = module.extension
    return extensions


extensions = load_extensions(
    Path(
        os.environ.get("KAEDE_VENDOR_DIR")
        or Path(__file__).resolve().parents[2] / "vendor/extensions"
    )
)
