"""Check a draft against the world as it is now, then make it real."""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import Config
from .overlay import Call, dig, find_record, payload, read_record, text_of
from .store import Op, Store, mentions, substitute


@dataclass
class Conflict:
    ops: list[Op]
    what: str
    live: dict | None


@dataclass
class Check:
    conflicts: list[Conflict] = field(default_factory=list)
    unchecked: list[Op] = field(default_factory=list)  # no way to read the record
    moved: list[str] = field(default_factory=list)  # changed since, but not in a field we write
    stale: list[str] = field(default_factory=list)  # read by the agent, not written, changed since


@dataclass
class Outcome:
    done: list[Op] = field(default_factory=list)
    stopped: Op | None = None
    reason: str = ""
    surprises: list[str] = field(default_factory=list)


_MISSING = object()
MAX_READS = 200


def check(config: Config, store: Store, draft: int, call: Call, integer_ids: set[str]) -> Check:
    """Compare what the agent saw with what is there now."""
    out = Check()
    staged = store.ops(draft, ("staged",))
    placeholders = {str(o.placeholder) for o in store.ops() if o.placeholder is not None}
    records: dict[tuple[str, str], list[Op]] = {}
    for op in staged:
        if op.kind in ("update", "delete") and op.rid not in placeholders:
            records.setdefault((op.resource, op.rid), []).append(op)
    for (resource, rid), ops in records.items():
        base, getter = ops[0].base, config.getter(resource)
        if base is None or getter is None:
            out.unchecked += ops
            continue
        try:
            live = read_record(config, getter, rid, resource in integer_ids, call)
        except LookupError as e:
            out.conflicts.append(Conflict(ops, str(e), None))
            continue
        moved = _differences(base, live)
        ours = {key for op in ops for key in op.changes}
        if any(op.kind == "delete" for op in ops):
            ours = set(moved)
        wanted: dict = {}
        for op in ops:
            wanted.update(op.changes)
        # Someone else making the same change is no conflict.
        clash = [k for k in moved if k in ours and (k not in wanted or live.get(k) != wanted[k])]
        if clash:
            what = "; ".join(f"{k}: was {base.get(k)!r}, is now {live.get(k)!r}" for k in clash)
            out.conflicts.append(Conflict(ops, f"{resource} {rid} was changed by someone else. {what}", live))
        elif moved:
            out.moved.append(f"{resource} {rid}: {', '.join(moved)}")
    reads = [r for r in store.reads(draft) if config.getter(r[0]) and (r[0], r[1]) not in records]
    if len(reads) > MAX_READS:
        out.stale.append(f"not looked at: {len(reads) - MAX_READS} of the {len(reads)} records the agent saw")
    for resource, rid, seen in reads[:MAX_READS]:
        try:
            live = read_record(config, config.getter(resource), rid, resource in integer_ids, call)
        except LookupError:
            out.stale.append(f"{resource} {rid} can no longer be read")
            continue
        # A list may show fewer fields than the record has; compare what was shown.
        moved = [k for k in seen if k in live and live[k] != seen[k]]
        if moved:
            out.stale.append(f"{resource} {rid}: {', '.join(moved)}")
    return out


def _differences(before: dict, after: dict) -> list[str]:
    keys = dict.fromkeys([*before, *after])
    return [k for k in keys if before.get(k, _MISSING) != after.get(k, _MISSING)]


def dependents(store: Store, op: Op) -> list[Op]:
    """Everything that makes no sense without ``op``."""
    out = [op]
    for later in store.ops(statuses=("staged",)):
        if later.id > op.id and any(
            o.placeholder is not None and mentions(later.args, o.placeholder) for o in out
        ):
            out.append(later)
    return out


def commit(config: Config, store: Store, draft: int, call: Call, integer_ids: set[str]) -> Outcome:
    """Carry out the staged operations in order and stop at the first problem.

    There is no rollback: most tools have no inverse, and pretending otherwise
    would be worse than stopping. Running it again continues where it stopped.
    """
    out = Outcome()
    store.set_draft(draft, "committing")
    for op in store.ops(draft):
        if op.status == "sending":
            out.stopped, out.reason = op, "an earlier commit was cut off here, so it may or may not have run"
            return out
    for op in store.ops(draft, ("staged",)):
        args = substitute(op.args, store.bindings())
        waiting = [p for p in store.unbound() if mentions(args, p)]
        if waiting:
            out.stopped, out.reason = op, f"it uses {waiting[0]}, a record that was never created"
            return out
        # Written down first: if we die now, nobody will send it twice by accident.
        store.update(op.id, status="sending")
        try:
            res = call(op.tool, args)
        except Exception as e:
            out.stopped, out.reason = (
                op,
                f"no clear answer from the server ({e}), so it may or may not have run",
            )
            return out
        if res.get("isError"):
            store.update(op.id, status="staged", detail=text_of(res)[:500])
            out.stopped, out.reason = op, f"the server refused it: {text_of(res)[:500]}"
            return out
        if op.kind == "create":
            real = _new_id(config, op, res)
            if real is None:
                store.update(op.id, status="done", detail="id not found in the answer")
                later = [o for o in dependents(store, op) if o.id != op.id]
                out.done.append(op)
                if later:
                    out.stopped = later[0]
                    out.reason = f"change {op.id} ran, but its answer holds no id for {op.placeholder}"
                    return out
                continue
            store.bind(op.placeholder, real)
        store.update(op.id, status="done")
        out.done.append(op)
        if op.kind == "update":
            _rebase(store, op)
    store.set_draft(draft, "committed")
    out.surprises = _verify(config, store, out.done, call, integer_ids)
    return out


def _rebase(store: Store, done: Op) -> None:
    """Our own change must not look like someone else's to the changes that follow."""
    for op in store.ops(statuses=("staged",)):
        if (op.resource, op.rid) == (done.resource, done.rid) and op.base is not None:
            store.update(op.id, base={**op.base, **substitute(done.changes, store.bindings())})


def _new_id(config: Config, op: Op, res: dict):
    tool, id_field, data = config.tool(op.tool), config.id_fields[op.resource], payload(res)
    record = find_record(data, tool.record, id_field, None)
    if record is not None:
        return record[id_field]
    return dig(data, f"{op.resource}_{id_field}")


def _verify(config: Config, store: Store, done: list[Op], call: Call, integer_ids: set[str]) -> list[str]:
    """Read everything back: did the world end up as the draft said it would?"""
    wanted: dict[tuple[str, str], dict | None] = {}
    bindings = store.bindings()
    for op in done:
        if op.kind == "action":
            continue
        rid = str(bindings.get(op.placeholder, op.rid)) if op.placeholder is not None else op.rid
        rid = str(substitute(rid, bindings))
        key = (op.resource, rid)
        if op.kind == "delete":
            wanted[key] = None
        else:
            wanted[key] = {**(wanted.get(key) or {}), **substitute(op.changes, bindings)}
    out = []
    for (resource, rid), fields in wanted.items():
        getter = config.getter(resource)
        if getter is None or fields is None:
            continue
        try:
            live = read_record(config, getter, rid, resource in integer_ids, call)
        except LookupError as e:
            out.append(str(e))
            continue
        for key, value in fields.items():
            if key not in live:
                out.append(f"{resource} {rid}: no field {key!r} to confirm")
            elif live[key] != value:
                out.append(f"{resource} {rid}: {key} is {live[key]!r}, the draft said {value!r}")
    return out
