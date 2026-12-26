"""Which tools read, which change a record, and which merely do something."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

KINDS = ("get", "list", "create", "update", "delete")


@dataclass(frozen=True)
class Tool:
    name: str
    kind: str  # one of KINDS, or "read" or "action"
    resource: str = ""
    id_arg: str = ""  # the argument that names the record
    patch_arg: str = ""  # the argument that holds the changes; empty: all other arguments
    set: dict = field(default_factory=dict)  # changes the tool implies, e.g. close_deal
    rename: dict = field(default_factory=dict)  # argument name -> field name
    items: str = ""  # where a list result keeps its records; empty: look for them
    record: str = ""  # where a single result keeps its record; empty: look for it

    def changes(self, args: dict) -> dict:
        source = args.get(self.patch_arg) if self.patch_arg else args
        out = {}
        for key, value in (source if isinstance(source, dict) else {}).items():
            if self.patch_arg or key != self.id_arg:
                out[self.rename.get(key, key)] = value
        return {**out, **self.set}


@dataclass(frozen=True)
class Config:
    command: list[str]
    tools: dict[str, Tool]
    id_fields: dict[str, str]  # resource -> field that holds its id
    state: Path
    days: float = 7  # how long people have to make the change the agent drafted
    bar: float = 0.85  # what the lower end of the score must reach
    per_day: int = 50  # how many trusted changes one tool may make in 24 hours

    def tool(self, name: str) -> Tool:
        # A tool nobody described might do anything, so it is held back.
        return self.tools.get(name) or Tool(name, "action")

    def getter(self, resource: str) -> Tool | None:
        return next((t for t in self.tools.values() if t.kind == "get" and t.resource == resource), None)


def load(path: Path) -> Config:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    command = data.get("server", {}).get("command")
    if not isinstance(command, list) or not command:
        raise ValueError(f'{path}: [server] needs command = ["program", "argument", ...]')
    tools: dict[str, Tool] = {}

    def add(tool: Tool) -> None:
        if tool.name in tools:
            raise ValueError(f"{path}: {tool.name} is described twice")
        tools[tool.name] = tool

    for name in data.get("reads", []):
        add(Tool(name, "read"))
    id_fields = {}
    for resource, spec in data.get("resource", {}).items():
        id_fields[resource] = spec.get("id_field", "id")
        for kind, entries in spec.items():
            if kind == "id_field":
                continue
            if kind not in KINDS:
                raise ValueError(f"{path}: unknown entry {kind!r} under resource.{resource}")
            for entry in entries if isinstance(entries, list) else [entries]:
                tool = Tool(name=entry.pop("tool"), kind=kind, resource=resource, **entry)
                if kind in ("get", "update", "delete") and not tool.id_arg:
                    raise ValueError(f"{path}: {tool.name} needs id_arg")
                add(tool)
    state = Path(data.get("state", ".draftlayer.db"))
    trust = data.get("trust", {})
    if unknown := set(trust) - {"days", "bar", "per_day"}:
        raise ValueError(f"{path}: unknown entry {min(unknown)!r} under trust")
    if not 0.5 <= trust.get("bar", 0.85) < 1:
        raise ValueError(f"{path}: trust.bar must be at least 0.5 and below 1")
    return Config([str(c) for c in command], tools, id_fields, path.resolve().parent / state, **trust)
