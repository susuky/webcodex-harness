from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import get_type_hints

from mcp import types
from pydantic import ConfigDict, create_model


class OutcomeUnknown(ValueError):
    """An external side effect may have happened without a confirmed result."""


def tool(permission: str = "read"):
    def decorate(fn):
        fn.permission = permission
        return fn

    return decorate


def _strip_schema_titles(obj):
    if isinstance(obj, dict):
        return {
            key: _strip_schema_titles(value)
            for key, value in obj.items()
            if not (key == "title" and isinstance(value, str))
        }
    if isinstance(obj, list):
        return [_strip_schema_titles(item) for item in obj]
    return obj


@dataclass
class Definition:
    name: str
    permission: str
    model: type
    description: str

    def spec(self) -> types.Tool:
        return types.Tool(
            name=self.name,
            description=self.description,
            inputSchema=_strip_schema_titles(self.model.model_json_schema()),
            annotations=types.ToolAnnotations(
                readOnlyHint=self.permission in {"read", "computer_observe"},
                # Opening a workspace only adds a task/job record and invokes the
                # fixed workspace_info reader. Its write permission is unchanged.
                destructiveHint=self.permission not in {"read", "computer_observe"}
                and (self.name, self.permission) != ("work_on_project", "write"),
                idempotentHint=self.permission in {"read", "computer_observe"},
                openWorldHint=self.permission
                in {"execute", "git_write", "extensions", "computer_observe", "computer_control"},
            ),
        )


def definitions(cls, *, remote: bool) -> dict[str, Definition]:
    result = {}
    for name, fn in inspect.getmembers(cls, inspect.isfunction):
        if not hasattr(fn, "permission"):
            continue
        hints = get_type_hints(fn, include_extras=True)
        fields = {}
        for key, p in inspect.signature(fn).parameters.items():
            if key == "self":
                continue
            fields[key] = (hints[key], ... if p.default is p.empty else p.default)
        if remote:
            fields["task_id"] = (str, ...)
            fields["request_id"] = (str | None, None)
        model = create_model(name + "Arguments", __config__=ConfigDict(extra="forbid"), **fields)
        description = inspect.getdoc(fn) or name
        result[name] = Definition(name, fn.permission, model, description)
    return result
