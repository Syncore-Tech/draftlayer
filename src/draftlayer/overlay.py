"""Answer the agent as if its draft had already happened."""

from __future__ import annotations

import json
from collections.abc import Callable

from .config import Config, Tool
from .store import LIVE, Op, Store, mentions, substitute

Call = Callable[[str, dict], dict]  # tool name and arguments to an MCP tool result


class Overlay:
    def __init__(self, config: Config, store: Store):
        self.config = config
        self.store = store
        self.integer_ids: set[str] = set()  # resources whose ids are numbers

    def handle(self, name: str, args: dict, upstream: Call) -> dict:
        # The agent may still use placeholders from a draft that has been committed.
        args = substitute(args, self.store.bindings())
        tool = self.config.tool(name)
        if tool.kind == "read":
            waiting = len(self.store.ops(statuses=LIVE))
            return with_note(
                upstream(name, args),
                f"This is saved data. The {waiting} waiting changes in your draft are not in it."
                if waiting
                else "",
            )
        if tool.kind == "get":
            return self._get(tool, args, upstream)
        if tool.kind == "list":
            return self._list(tool, args, upstream)
        return self._stage(tool, args, upstream)

    # reading

    def _get(self, tool: Tool, args: dict, upstream: Call) -> dict:
        rid = str(args.get(tool.id_arg, ""))
        ops = self._ops_on(tool.resource, rid)
        created = next((o for o in ops if o.kind == "create"), None)
        if any(o.kind == "delete" for o in ops):
            return error(f"{tool.resource} {rid} is deleted in the current draft.")
        if created:
            record = self._apply({}, ops)
            return result(record, "Drafted, not saved yet. Fields the server fills in are missing.")
        live = upstream(tool.name, args)
        data = payload(live)
        record = find_record(data, tool.record, self._id_field(tool), rid)
        if live.get("isError") or record is None:
            return with_note(live, self._unapplied(ops))
        self.store.saw(tool.resource, rid, record)
        if not ops:
            return live
        changed = self._apply(record, ops)
        record.clear()
        record.update(changed)
        return replace_payload(live, data, f"Includes your drafted changes ({_numbers(ops)}), not saved yet.")

    def _list(self, tool: Tool, args: dict, upstream: Call) -> dict:
        live = upstream(tool.name, args)
        pending = [o for o in self.store.ops(statuses=LIVE) if o.resource == tool.resource]
        data = payload(live)
        items = find_items(data, tool.items, self._id_field(tool))
        if live.get("isError"):
            return live
        if items is None:
            return with_note(live, self._unapplied(pending))
        by_rid: dict[str, list[Op]] = {}
        for op in pending:
            by_rid.setdefault(op.rid, []).append(op)
        with self.store.transaction():
            for item in items:
                self.store.saw(tool.resource, str(item.get(self._id_field(tool))), item)
        kept, touched = [], False
        for item in items:
            rid = str(item.get(self._id_field(tool)))
            ops = by_rid.pop(rid, [])
            touched = touched or bool(ops)
            if not any(o.kind == "delete" for o in ops):
                kept.append(self._apply(item, ops))
        items[:] = kept
        # Whether the server's filter would match these is not ours to guess.
        others = [
            {self._id_field(tool): rid} | self._apply({}, ops)
            for rid, ops in by_rid.items()
            if not any(o.kind == "delete" for o in ops)
        ]
        note = "Includes your drafted changes, not saved yet." if touched else ""
        if others:
            shown = "\n".join(json.dumps(o, ensure_ascii=False) for o in others[:50])
            more = f"\n... and {len(others) - 50} more" if len(others) > 50 else ""
            note += (
                f"\nThe search ran on saved data. These {tool.resource} records are new or changed in your "
                f"draft and may match too:\n{shown}{more}"
            )
        return replace_payload(live, data, note.strip()) if note else live

    # writing

    def _stage(self, tool: Tool, args: dict, upstream: Call) -> dict:
        rid = str(args.get(tool.id_arg, "")) if tool.kind in ("update", "delete") else ""
        base = None
        if rid:
            ops = self._ops_on(tool.resource, rid)
            if any(o.kind == "delete" for o in ops):
                return error(f"{tool.resource} {rid} is deleted in the current draft.")
            if ops:
                base = ops[0].base
            else:
                try:
                    base = self._read_live(tool.resource, rid, upstream)
                except LookupError as e:
                    return error(f"Nothing was drafted: {e}")
                seen = self.store.last_seen(tool.resource, rid)
                moved = [k for k in seen or {} if base is not None and k in base and base[k] != seen[k]]
                if moved:
                    # The agent decided on something that is no longer true.
                    self.store.saw(tool.resource, rid, base)
                    return error(
                        f"Nothing was drafted: {tool.resource} {rid} was changed by someone else after "
                        f"you read it ({', '.join(moved)}). "
                        f"It is now {json.dumps(base, ensure_ascii=False)}. "
                        "Decide again, and repeat the call if it is still right."
                    )
        changes = tool.changes(args)
        # Imported here because trial builds on this module.
        from .trial import may_run

        with self.store.transaction():
            trusted = (
                may_run(self.config, self.store, tool, args, changes, base)
                and not self._ops_on(tool.resource, rid)
                and not any(mentions(args, p) for p in self.store.unbound())
            )
            placeholder = None
            if tool.kind == "create":
                placeholder = self.store.new_placeholder(tool.resource, tool.resource in self.integer_ids)
                rid = str(placeholder)
                changes = {self._id_field(tool): placeholder, **changes}
            number = self.store.add(
                {
                    "tool": tool.name,
                    "kind": tool.kind,
                    "resource": tool.resource,
                    "rid": rid,
                    "args": args,
                    "changes": changes,
                    "base": base,
                    "placeholder": placeholder,
                    "status": "sending" if trusted else "staged",
                }
            )
        if trusted:
            return self._run(tool, args, number, upstream)
        if tool.kind == "action":
            return result(
                {"status": "held", "draft_change": number},
                f"{tool.name} has NOT run. It is held as change {number} until a person approves the draft. "
                "Carry on, but do not rely on or report its effect as done.",
            )
        ops = self._ops_on(tool.resource, rid)
        if tool.kind == "delete":
            return result({"status": "drafted", "draft_change": number}, "Drafted, not done yet.")
        note = f"Drafted as change {number}, not saved yet. Later reads include it."
        if tool.kind == "create":
            note += f" {json.dumps(placeholder)} is a temporary id; you can use it in other calls."
        return result(self._apply(base or {}, ops), note)

    def _run(self, tool: Tool, args: dict, number: int, upstream: Call) -> dict:
        """A kind of change that has earned it. It was written down first, as in a commit."""
        rid = str(args[tool.id_arg])
        try:
            live = upstream(tool.name, args)
        except Exception as e:
            return error(
                f"No clear answer from the server ({e}), so {tool.name} may or may not have run. "
                "Do not repeat it; a person has to look."
            )
        if live.get("isError"):
            self.store.update(number, status="refused", detail=text_of(live)[:500])
            return live
        with self.store.transaction():
            self.store.update(number, status="auto")
            done = next(o for o in self.store.ops(statuses=("auto",)) if o.id == number)
            self.store.rebase(done)
        try:
            # So that the agent's own change does not look like someone else's to it.
            self.store.saw(tool.resource, rid, self._read_live(tool.resource, rid, upstream))
        except Exception:
            pass  # the change is made; at worst the agent has to read the record again
        return with_note(live, "Saved for real. This kind of change no longer needs approval.")

    def _read_live(self, resource: str, rid: str, upstream: Call) -> dict | None:
        """The saved record, None if there is no way to read it."""
        getter = self.config.getter(resource)
        if getter is None:
            return None
        return read_record(self.config, getter, rid, resource in self.integer_ids, upstream)

    def _ops_on(self, resource: str, rid: str) -> list[Op]:
        return [o for o in self.store.ops(statuses=LIVE) if o.resource == resource and o.rid == rid]

    def _apply(self, record: dict, ops: list[Op]) -> dict:
        record = dict(record)
        for op in ops:
            record.update(op.changes)
        return record

    def _unapplied(self, ops: list[Op]) -> str:
        if not ops:
            return ""
        lines = "\n".join(f"  {o.id}. {o.tool} {json.dumps(o.args, ensure_ascii=False)}" for o in ops[:50])
        return f"This is saved data. These changes in your draft are not shown in it:\n{lines}"

    def _id_field(self, tool: Tool) -> str:
        return self.config.id_fields[tool.resource]


def read_record(config: Config, getter: Tool, rid: str, integer: bool, upstream: Call) -> dict:
    value = int(rid) if integer and rid.lstrip("-").isdigit() else rid
    live = upstream(getter.name, {getter.id_arg: value})
    record = find_record(payload(live), getter.record, config.id_fields[getter.resource], rid)
    if live.get("isError") or record is None:
        raise LookupError(f"could not read {getter.resource} {rid}: {text_of(live)[:200]}")
    return record


def _numbers(ops: list[Op]) -> str:
    return "change " + ", ".join(str(o.id) for o in ops)


# Tool results. A server may answer with structured content, with JSON as text, or both.


def payload(res: dict):
    if "structuredContent" in res:
        return res["structuredContent"]
    try:
        return json.loads(text_of(res))
    except ValueError:
        return None


def text_of(res: dict) -> str:
    blocks = res.get("content") or []
    return "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")


def result(data, note: str = "") -> dict:
    content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]
    return with_note({"content": content}, note)


def error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def with_note(res: dict, note: str) -> dict:
    if not note:
        return res
    # Clients may show the agent only the structured part, and the note would be lost.
    out = {k: v for k, v in res.items() if k != "structuredContent"}
    content = res.get("content") or []
    if "structuredContent" in res and not text_of(res):
        text = json.dumps(res["structuredContent"], ensure_ascii=False)
        content = [*content, {"type": "text", "text": text}]
    return {**out, "content": [*content, {"type": "text", "text": f"[draftlayer] {note}"}]}


def replace_payload(live: dict, data, note: str) -> dict:
    out = {k: v for k, v in live.items() if k != "structuredContent"}
    return with_note(
        {**out, "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}, note
    )


def dig(data, path: str):
    for key in path.split("."):
        data = data.get(key) if isinstance(data, dict) else None
    return data


def find_items(data, path: str, id_field: str) -> list[dict] | None:
    """The list of records inside a result."""
    found = dig(data, path) if path else data
    if isinstance(found, dict) and not path:
        lists = [v for v in found.values() if _is_records(v, id_field)]
        # Two candidate lists would be a guess, unless only one holds anything.
        full = [v for v in lists if v]
        found = full[0] if len(full) == 1 else lists[0] if len(lists) == 1 else None
    return found if _is_records(found, id_field) else None


def _is_records(value, id_field: str) -> bool:
    return isinstance(value, list) and all(isinstance(v, dict) and id_field in v for v in value)


def find_record(data, path: str, id_field: str, rid: str | None) -> dict | None:
    """The record inside a result; with ``rid`` it must be that one."""

    def fits(value) -> bool:
        return isinstance(value, dict) and id_field in value and rid in (None, str(value[id_field]))

    if path:
        found = dig(data, path)
        return found if fits(found) else None
    if fits(data):
        return data
    inner = [v for v in data.values() if fits(v)] if isinstance(data, dict) else []
    return inner[0] if len(inner) == 1 else None
