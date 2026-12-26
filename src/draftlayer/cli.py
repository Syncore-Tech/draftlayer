"""Let an agent work in a draft, then review and commit the result."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, config, infer, trial
from .commit import check, commit, dependents
from .mcp import Client, RpcError
from .proxy import Proxy
from .store import Op, Store, digest, mentions


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except (ValueError, OSError, RpcError, LookupError) as e:
        print(f"draftlayer: {e}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nstopped; nothing more was sent", file=sys.stderr)
        return 130


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="draftlayer", description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(required=True, metavar="COMMAND")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", type=Path, default=Path("draftlayer.toml"))

    c = sub.add_parser("init", parents=[common], help="write a first config for an MCP server")
    c.add_argument("server", nargs="+", metavar="-- COMMAND", help="how to start the server")
    c.set_defaults(run=_init)
    c = sub.add_parser("proxy", parents=[common], help="run as an MCP server; point your agent at this")
    c.set_defaults(run=_proxy)
    c = sub.add_parser("show", parents=[common], help="show the draft")
    c.add_argument("--json", action="store_true")
    c.set_defaults(run=_show)
    c = sub.add_parser("drop", parents=[common], help="remove changes, and whatever depends on them")
    c.add_argument("change", type=int, nargs="+")
    c.set_defaults(run=_drop)
    c = sub.add_parser("commit", parents=[common], help="check for conflicts, ask, and make it real")
    c.add_argument("--check", action="store_true", help="only check")
    c.add_argument(
        "--plan", metavar="CODE", help="approve without a question, if the draft still has this code"
    )
    c.set_defaults(run=_commit)
    c = sub.add_parser("overwrite", parents=[common], help="settle a conflict: the draft wins")
    c.add_argument("change", type=int)
    c.set_defaults(run=_overwrite)
    c = sub.add_parser("settle", parents=[common], help="after an interrupted commit: did this change run?")
    c.add_argument("change", type=int)
    c.add_argument("answer", choices=("ran", "did-not-run"))
    c.add_argument("--id", help="the id of the record it created, if it ran")
    c.set_defaults(run=_settle)
    c = sub.add_parser("grade", parents=[common], help="compare drafted updates with what people did since")
    c.set_defaults(run=_grade)
    c = sub.add_parser("trust", parents=[common], help="show the scores; let a proven kind of change through")
    group = c.add_mutually_exclusive_group()
    group.add_argument("--grant", metavar="TOOL.FIELD", help="stop asking for this one")
    group.add_argument("--revoke", metavar="TOOL.FIELD", help="ask again, and start the score from zero")
    c.set_defaults(run=_trust)
    c = sub.add_parser("discard", parents=[common], help="throw the whole draft away")
    c.set_defaults(run=_discard)
    return p


def _init(args: argparse.Namespace) -> int:
    if args.config.exists():
        raise ValueError(f"{args.config} exists already")
    with Client(args.server) as client:
        text = infer.infer(client.tools(), args.server)
    args.config.write_text(text, encoding="utf-8")
    print(text)
    print(f"Wrote {args.config}. Check it, then point your agent at: draftlayer proxy --config {args.config}")
    return 0


def _proxy(args: argparse.Namespace) -> int:
    cfg = config.load(args.config)
    Proxy(cfg, Store(cfg.state)).run(sys.stdin)
    return 0


def _open(args: argparse.Namespace) -> tuple[config.Config, Store, int | None]:
    cfg = config.load(args.config)
    store = Store(cfg.state)
    return cfg, store, store.current()


def _show(args: argparse.Namespace) -> int:
    _, store, draft = _open(args)
    ops = store.ops(draft, ("staged", "sending")) if draft else []
    if args.json:
        print(json.dumps({"draft": draft, "plan": digest(ops), "changes": ops}, indent=2, ensure_ascii=False))
    elif not ops:
        print("The draft is empty.")
    else:
        _print(store, ops)
    return 0


def _print(store: Store, ops: list[Op]) -> None:
    count = len(ops)
    print(f"Draft {ops[0].draft}: {count} change{'s' * (count != 1)}, plan {digest(ops)}")
    made = {o.placeholder: o.id for o in ops if o.placeholder is not None}
    current: dict[tuple[str, str], dict] = {}
    for op in ops:
        needs = [n for p, n in made.items() if n != op.id and mentions(op.args, p)]
        after = f"   (needs {', '.join(map(str, needs))})" if needs else ""
        state = "   ** interrupted: see `draftlayer settle` **" if op.status == "sending" else ""
        subject = f"{op.resource} {op.rid}" if op.resource else ""
        print(f"\n{op.id:4}  {op.kind:7} {subject}  via {op.tool}{after}{state}")
        if op.detail:
            print(f"        last answer: {op.detail}")
        if op.kind == "action":
            for key, value in op.args.items():
                print(f"        {key}: {_value(value)}")
            continue
        before = current.setdefault((op.resource, op.rid), dict(op.base or {}))
        if op.kind == "delete":
            for key, value in before.items():
                print(f"      - {key}: {_value(value)}")
        for key, value in op.changes.items():
            if op.kind == "create":
                print(f"      + {key}: {_value(value)}")
            elif op.kind == "update":
                old = _value(before[key]) if key in before else "(unknown)"
                print(f"      ~ {key}: {old} -> {_value(value)}")
        before.update(op.changes)


def _value(value) -> str:
    # json.dumps also makes control characters visible, so text cannot redraw the terminal.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f").replace("\x9b", "\\u009b")


def _find(store: Store, draft: int | None, number: int, status: str = "staged") -> Op:
    for op in store.ops(draft, (status,)) if draft else []:
        if op.id == number:
            return op
    raise LookupError(f"there is no such change in this state: {number}")


def _drop(args: argparse.Namespace) -> int:
    _, store, draft = _open(args)
    with store.transaction():
        dropped = {o.id: o for n in args.change for o in dependents(store, _find(store, draft, n))}
        for op in dropped.values():
            store.update(op.id, status="dropped")
            if op.kind == "update" and op.id in args.change:
                for field in op.changes:
                    store.judge(op, field, "rejected")
    for op in dropped.values():
        print(f"dropped {op.id}: {op.tool}")
    return 0


def _integer_ids(cfg: config.Config, client: Client) -> set[str]:
    out = set()
    for spec in client.tools():
        tool = cfg.tool(spec["name"])
        kind = (spec.get("inputSchema", {}).get("properties", {}).get(tool.id_arg) or {}).get("type")
        if tool.id_arg and kind in ("integer", "number"):
            out.add(tool.resource)
    return out


def _commit(args: argparse.Namespace) -> int:
    cfg, store, draft = _open(args)
    ops = store.ops(draft, ("staged",)) if draft else []
    interrupted = store.ops(draft, ("sending",)) if draft else []
    if interrupted:
        _print(store, interrupted)
        print(
            "\nIt may or may not have run. Look, then tell me: draftlayer settle",
            interrupted[0].id,
            "ran|did-not-run",
        )
        return 1
    if not ops:
        print("The draft is empty.")
        return 0
    plan = digest(ops)
    if args.plan and args.plan != plan:
        raise ValueError(f"the draft has changed: its plan is {plan}, not {args.plan}. Look at it again.")
    with Client(cfg.command) as client:
        numbers = _integer_ids(cfg, client)
        _print(store, ops)
        found = check(cfg, store, draft, client.call, numbers)
        _print_check(found)
        if found.conflicts:
            print("\nNothing was sent. Settle each conflict with `drop N` (theirs wins) or `overwrite N`.")
            return 1
        if args.check:
            return 0
        if not args.plan:
            if not sys.stdin.isatty():
                raise ValueError(f"to approve without a terminal, pass --plan {plan}")
            if (
                input(f"\nMake these {len(ops)} changes real? Type {plan[:4]} to approve: ").strip()
                != plan[:4]
            ):
                print("Nothing was sent.")
                return 1
        with store.transaction():
            if digest(store.ops(draft, ("staged",))) != plan:
                raise ValueError("the draft changed while you were reading it. Nothing was sent.")
            # From here on the agent's new changes go to a new draft.
            store.set_draft(draft, "committing")
        out = commit(cfg, store, draft, client.call, numbers)
    print(f"\n{len(out.done)} of {len(ops)} changes made.")
    for line in out.surprises:
        print(f"  not as drafted: {line}")
    if out.stopped:
        print(f"Stopped at change {out.stopped.id} ({out.stopped.tool}): {out.reason}")
        print("Earlier changes stay in place. `commit` continues from here; `drop` leaves this one out.")
        return 1
    return 0


def _print_check(found) -> None:
    if found.unchecked:
        print(f"\nCannot check for conflicts: {', '.join(str(o.id) for o in found.unchecked)}")
    if found.moved:
        print("\nChanged by someone else, in fields the draft leaves alone:")
        print("\n".join(f"  {line}" for line in found.moved))
    if found.stale:
        print("\nThe agent read these before they changed. Is its plan still right?")
        print("\n".join(f"  {line}" for line in found.stale))
    for c in found.conflicts:
        print(f"\nCONFLICT in {', '.join(str(o.id) for o in c.ops)}: {c.what}")


def _overwrite(args: argparse.Namespace) -> int:
    cfg, store, draft = _open(args)
    op = _find(store, draft, args.change)
    with Client(cfg.command) as client:
        found = check(cfg, store, draft, client.call, _integer_ids(cfg, client))
    conflict = next((c for c in found.conflicts if any(o.id == op.id for o in c.ops)), None)
    if conflict is None:
        raise LookupError(f"change {op.id} has no conflict")
    if conflict.live is None:
        raise LookupError(f"{conflict.what}. It can only be dropped.")
    for o in conflict.ops:
        store.update(o.id, base=conflict.live)
    print("The draft now starts from the current record. Run `commit` to look at it again.")
    return 0


def _settle(args: argparse.Namespace) -> int:
    _, store, draft = _open(args)
    op = _find(store, draft, args.change, "sending")
    if args.answer == "did-not-run":
        store.update(op.id, status="staged")
    else:
        if op.placeholder is not None:
            if not args.id:
                raise ValueError("this change creates a record; pass its real id with --id")
            store.bind(op.placeholder, int(args.id) if isinstance(op.placeholder, int) else args.id)
        store.update(op.id, status="done", detail="settled by hand")
        if not store.ops(draft, ("staged", "sending")):
            store.set_draft(draft, "committed")
    print("Noted.")
    return 0


def _grade(args: argparse.Namespace) -> int:
    cfg, store, _ = _open(args)
    with Client(cfg.command) as client:
        problems = trial.grade(cfg, store, client.call, _integer_ids(cfg, client))
    _print_scores(cfg, store)
    for line in problems:
        print(f"  ! {line}")
    return 0


def _trust(args: argparse.Namespace) -> int:
    cfg, store, _ = _open(args)
    name = args.grant or args.revoke
    if not name:
        _print_scores(cfg, store)
        return 0
    tool, _, field = name.partition(".")
    with store.transaction():
        score = next((s for s in trial.scores(store) if (s.tool, s.field) == (tool, field)), None)
        if score is None:
            raise LookupError(f"nothing is known about {name}")
        if args.revoke:
            store.set_trust(tool, field, False)
            print(f"{name} needs approval again, and its score starts from zero.")
            return 0
        if score.trusted:
            raise ValueError(f"{name} is trusted already")
        if score.floor < cfg.bar:
            raise ValueError(f"{name} is at {score.floor:.0%}, and the bar is {cfg.bar:.0%}")
        store.set_trust(tool, field, True)
    print(
        f"{name} now runs without approval, at most {cfg.per_day} times a day.\n"
        f"Take it back with --revoke {name}"
    )
    return 0


def _print_scores(cfg: config.Config, store: Store) -> None:
    found = trial.scores(store)
    if not found:
        print(
            "Nothing graded yet. Let the agent draft while people work as usual, then run `draftlayer grade`."
        )
        return
    for s in found:
        n = s.counts.get
        print(f"\n{s.tool}.{s.field}")
        if s.trusted:
            print(
                f"  runs without approval: {n('kept', 0)} kept, "
                f"{n('undone', 0)} undone, {n('moved on', 0)} moved on"
            )
            continue
        print(f"  people did the same {s.right} of {s.total} times; at least {s.floor:.0%} can be relied on")
        print(
            f"  otherwise: {n('different', 0)} done differently, "
            f"{n('untouched', 0)} not done in {cfg.days:g} days, "
            f"{n('rejected', 0)} dropped in review"
        )
        if n("approved"):
            print(f"  not counted: {n('approved')} approved by someone who saw the draft")
        if s.floor >= cfg.bar:
            print(f"  ready: draftlayer trust --grant {s.tool}.{s.field}")


def _discard(args: argparse.Namespace) -> int:
    _, store, draft = _open(args)
    if draft is None:
        print("The draft is empty.")
        return 0
    with store.transaction():
        if store.ops(draft, ("sending",)):
            raise ValueError("a commit was interrupted; settle that change first")
        for op in store.ops(draft, ("staged",)):
            store.update(op.id, status="dropped")
        store.set_draft(draft, "discarded")
    print(f"Draft {draft} discarded. Changes already made stay in place.")
    return 0
