"""Grade drafted updates against what people did, and let proven ones through.

Every drafted update keeps the record as it was. Reading the record again some
days later shows whether people made the same change, so nobody has to label
anything. Only updates can be graded this way: a message leaves no record to
read, and a failed read is no proof that someone deleted the record.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from .config import Config, Tool
from .overlay import Call, read_record
from .store import Op, Store

GOOD = ("same",)
BAD = ("different", "untouched", "rejected")
RECENT = 20  # how many outcomes of a trusted field decide whether it stays trusted
_MISSING = object()


@dataclass
class Score:
    tool: str
    field: str
    counts: dict[str, int]
    trusted: bool

    @property
    def right(self) -> int:
        return sum(self.counts.get(v, 0) for v in GOOD)

    @property
    def total(self) -> int:
        return self.right + sum(self.counts.get(v, 0) for v in BAD)

    @property
    def floor(self) -> float:
        return wilson(self.right, self.total)


def wilson(right: int, total: int, z: float = 1.96) -> float:
    """Lower end of the 95% interval: 9 of 10 is weaker evidence than 90 of 100."""
    if not total:
        return 0.0
    p = right / total
    middle = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return (middle - spread) / (1 + z * z / total)


def grade(
    config: Config, store: Store, call: Call, integer_ids: set[str], now: float | None = None
) -> list[str]:
    """Look at the records again. Returns what could not be read and what lost its trust."""
    now = time.time() if now is None else now
    problems = []
    placeholders = {str(p) for p in store.unbound()}
    records: dict[tuple[str, str], list[Op]] = {}
    for op in store.ungraded():
        if op.kind == "update" and op.base is not None and op.rid not in placeholders:
            records.setdefault((op.resource, op.rid), []).append(op)
    for (resource, rid), ops in records.items():
        getter = config.getter(resource)
        if getter is None:
            continue
        try:
            live = read_record(config, getter, rid, resource in integer_ids, call)
        except LookupError as e:
            problems.append(str(e))
            continue
        with store.transaction():
            for op in ops:
                _grade(store, op, ops, live, now - op.time >= config.days * 86400)
    for score in scores(store):
        if score.trusted:
            recent = store.recent_outcomes(score.tool, score.field, RECENT)
            undone = recent.count("undone")
            if undone > (1 - config.bar) * RECENT:
                store.set_trust(score.tool, score.field, False)
                problems.append(
                    f"{score.tool}.{score.field} lost its trust: "
                    f"people undid {undone} of the last {len(recent)}"
                )
    return problems


def _grade(store: Store, op: Op, ops: list[Op], live: dict, over: bool) -> None:
    decided = store.verdicts_on(op.id)
    for field, wanted in op.changes.items():
        if field in decided:
            continue
        before, after = op.base.get(field, _MISSING), live.get(field, _MISSING)
        verdict = None
        if any(o.id > op.id and o.status == op.status and field in o.changes for o in ops):
            verdict = "superseded"
        elif before == wanted:
            verdict = "no change"  # agreeing with what was there already proves nothing
        elif op.status == "auto":
            if over:
                verdict = "undone" if after == before else "kept" if after == wanted else "moved on"
        elif after == wanted:
            verdict = "same"
        elif over:
            verdict = "untouched" if after == before else "different"
        if verdict:
            store.judge(op, field, verdict)
            decided.add(field)
    if decided >= set(op.changes):
        # Out of the draft, so that the agent sees the real record again.
        store.update(op.id, status="ran" if op.status == "auto" else "graded")


def scores(store: Store) -> list[Score]:
    trusted = store.trusted()
    out: dict[tuple[str, str], Score] = {}
    for tool, field, verdict, count in store.verdict_counts():
        score = out.setdefault((tool, field), Score(tool, field, {}, (tool, field) in trusted))
        score.counts[verdict] = count
    for tool, field in trusted:
        out.setdefault((tool, field), Score(tool, field, {}, True))
    return sorted(out.values(), key=lambda s: (s.tool, s.field))


def may_run(config: Config, store: Store, tool: Tool, args: dict, changes: dict, base: dict | None) -> bool:
    """Whether this update needs no approval. The caller has ruled out drafts on the same record."""
    if tool.kind != "update" or not base or not changes:
        return False
    if tool.patch_arg and not set(args) <= {tool.id_arg, tool.patch_arg}:
        return False  # an argument beside the changes, such as notify=true, was never graded
    trusted = store.trusted()
    if any((tool.name, field) not in trusted for field in changes):
        return False
    return store.ran_since(tool.name, time.time() - 86400) < config.per_day
