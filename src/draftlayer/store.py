"""Everything a draft holds, in one SQLite file."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS drafts (id INTEGER PRIMARY KEY, status TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ops (
    id INTEGER PRIMARY KEY, draft INTEGER NOT NULL, time REAL NOT NULL,
    tool TEXT NOT NULL, kind TEXT NOT NULL, resource TEXT NOT NULL, rid TEXT NOT NULL,
    args TEXT NOT NULL, changes TEXT NOT NULL, base TEXT, placeholder TEXT,
    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS reads (
    draft INTEGER NOT NULL, resource TEXT NOT NULL, rid TEXT NOT NULL, record TEXT NOT NULL,
    PRIMARY KEY (draft, resource, rid));
CREATE TABLE IF NOT EXISTS verdicts (
    op INTEGER NOT NULL, tool TEXT NOT NULL, field TEXT NOT NULL, verdict TEXT NOT NULL, time REAL NOT NULL,
    PRIMARY KEY (op, field));
CREATE TABLE IF NOT EXISTS trust (
    tool TEXT NOT NULL, field TEXT NOT NULL, trusted INTEGER NOT NULL, since REAL NOT NULL,
    PRIMARY KEY (tool, field));
CREATE TABLE IF NOT EXISTS ids (placeholder TEXT PRIMARY KEY, real TEXT NOT NULL);
"""
# staged: waiting. sending: handed to the server, outcome not yet known.
# auto: ran without approval, and once graded: ran. graded: left the draft without running, see trial.py.
LIVE = ("staged", "sending")


class Op(dict):
    __getattr__ = dict.__getitem__


class Store:
    def __init__(self, path: Path):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        path.chmod(0o600)
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self):
        """Exclusive across threads and across processes."""
        with self._lock:
            if self._db.in_transaction:
                yield
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # drafts

    def open_draft(self) -> int:
        with self.transaction():
            rows = self._all("SELECT id FROM drafts WHERE status = 'open'")
            if rows:
                return rows[0]["id"]
            return self._db.execute(
                "INSERT INTO drafts (status, created) VALUES ('open', ?)", (time.time(),)
            ).lastrowid

    def drafts(self) -> list[Op]:
        return [Op(r) for r in self._all("SELECT * FROM drafts ORDER BY id")]

    def current(self) -> int | None:
        """The draft a person deals with next: an unfinished commit goes first."""
        rows = self._all(
            """SELECT id FROM drafts WHERE status = 'committing' OR
               (status = 'open' AND EXISTS (
                   SELECT 1 FROM ops WHERE draft = drafts.id AND status IN ('staged', 'sending')))
               ORDER BY id LIMIT 1"""
        )
        return rows[0]["id"] if rows else None

    def set_draft(self, draft: int, status: str) -> None:
        with self.transaction():
            self._db.execute("UPDATE drafts SET status = ? WHERE id = ?", (status, draft))

    # operations

    def add(self, op: dict) -> int:
        with self.transaction():
            row = {
                "draft": self.open_draft(),
                "time": time.time(),
                "status": "staged",
                "base": None,
                "placeholder": None,
                **op,
            }
            for key in ("args", "changes", "base", "placeholder"):
                row[key] = None if row[key] is None else json.dumps(row[key])
            names = ", ".join(row)
            marks = ", ".join("?" * len(row))
            return self._db.execute(f"INSERT INTO ops ({names}) VALUES ({marks})", (*row.values(),)).lastrowid

    def ops(self, draft: int | None = None, statuses: tuple[str, ...] = ()) -> list[Op]:
        """Operations of one draft, or of every draft not yet finished."""
        if draft is None:
            rows = self._all(
                """SELECT ops.* FROM ops JOIN drafts ON drafts.id = ops.draft
                   WHERE drafts.status IN ('open', 'committing') ORDER BY ops.id"""
            )
        else:
            rows = self._all("SELECT * FROM ops WHERE draft = ? ORDER BY id", draft)
        out = []
        for row in rows:
            op = Op(row)
            for key in ("args", "changes", "base", "placeholder"):
                op[key] = None if op[key] is None else json.loads(op[key])
            if not statuses or op.status in statuses:
                out.append(op)
        return out

    def update(self, op_id: int, **values) -> None:
        with self.transaction():
            for key, value in values.items():
                if key in ("base", "args"):
                    value = json.dumps(value)
                self._db.execute(f"UPDATE ops SET {key} = ? WHERE id = ?", (value, op_id))

    def rebase(self, done: Op) -> None:
        """Our own change must not look like someone else's to the changes that follow."""
        for op in self.ops(statuses=("staged",)):
            if (op.resource, op.rid) == (done.resource, done.rid) and op.base is not None:
                self.update(op.id, base={**op.base, **substitute(done.changes, self.bindings())})

    # how drafted updates compare with what people did

    def ungraded(self) -> list[Op]:
        rows = self._all("SELECT DISTINCT draft FROM ops WHERE status IN ('staged', 'auto')")
        return [op for r in rows for op in self.ops(r["draft"], ("staged", "auto"))]

    def judge(self, op: Op, field: str, verdict: str) -> None:
        with self.transaction():
            row = (op.id, op.tool, field, verdict, time.time())
            self._db.execute("INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?, ?, ?)", row)

    def verdicts_on(self, op_id: int) -> set[str]:
        return {r["field"] for r in self._all("SELECT field FROM verdicts WHERE op = ?", op_id)}

    def verdict_counts(self) -> list[tuple[str, str, str, int]]:
        """Since trust in the field was last given or taken."""
        rows = self._all(
            """SELECT v.tool, v.field, verdict, COUNT(*) AS n FROM verdicts v
               LEFT JOIN trust t ON t.tool = v.tool AND t.field = v.field
               WHERE v.time > COALESCE(t.since, 0) GROUP BY v.tool, v.field, verdict"""
        )
        return [(r["tool"], r["field"], r["verdict"], r["n"]) for r in rows]

    def recent_outcomes(self, tool: str, field: str, limit: int) -> list[str]:
        rows = self._all(
            """SELECT verdict FROM verdicts WHERE tool = ? AND field = ?
               AND verdict IN ('kept', 'undone', 'moved on')
               AND time > (SELECT since FROM trust WHERE tool = ? AND field = ?)
               ORDER BY op DESC LIMIT ?""",
            *(tool, field, tool, field, limit),
        )
        return [r["verdict"] for r in rows]

    def trusted(self) -> set[tuple[str, str]]:
        return {(r["tool"], r["field"]) for r in self._all("SELECT * FROM trust WHERE trusted")}

    def set_trust(self, tool: str, field: str, trusted: bool) -> None:
        with self.transaction():
            row = (tool, field, int(trusted), time.time())
            self._db.execute("INSERT OR REPLACE INTO trust VALUES (?, ?, ?, ?)", row)

    def ran_since(self, tool: str, since: float) -> int:
        rows = self._all(
            """SELECT COUNT(*) AS n FROM ops
               WHERE tool = ? AND time > ? AND status IN ('auto', 'ran', 'sending')""",
            tool,
            since,
        )
        return rows[0]["n"]

    def new_placeholder(self, resource: str, integer: bool) -> str | int:
        """An id that cannot be mistaken for a real one, wherever it turns up."""
        n = self._all("SELECT COALESCE(MAX(id), 0) + 1 AS n FROM ops")[0]["n"]
        return -(900_000_000 + n) if integer else f"draft-{resource}-{n}"

    # what the agent has seen

    def saw(self, resource: str, rid: str, record: dict) -> None:
        with self.transaction():
            self._db.execute(
                "INSERT OR REPLACE INTO reads VALUES (?, ?, ?, ?)",
                (self.open_draft(), resource, rid, json.dumps(record)),
            )

    def last_seen(self, resource: str, rid: str) -> dict | None:
        """The saved record as the agent last saw it while working on the open draft."""
        rows = self._all(
            """SELECT record FROM reads JOIN drafts ON drafts.id = draft
               WHERE status = 'open' AND resource = ? AND rid = ?""",
            resource,
            rid,
        )
        return json.loads(rows[0]["record"]) if rows else None

    def reads(self, draft: int) -> list[tuple[str, str, dict]]:
        rows = self._all("SELECT * FROM reads WHERE draft = ? ORDER BY resource, rid", draft)
        return [(r["resource"], r["rid"], json.loads(r["record"])) for r in rows]

    # placeholders and the real ids they turned into

    def bind(self, placeholder: str | int, real: str | int) -> None:
        with self.transaction():
            row = (json.dumps(placeholder), json.dumps(real))
            self._db.execute("INSERT OR REPLACE INTO ids VALUES (?, ?)", row)
            self._db.execute(
                "UPDATE ops SET rid = ? WHERE rid = ? AND status = 'staged'", (str(real), str(placeholder))
            )

    def unbound(self) -> list[str | int]:
        """Placeholders that never became real, including those of dropped changes."""
        rows = self._all("SELECT placeholder FROM ops WHERE placeholder IS NOT NULL")
        return [p for p in (json.loads(r["placeholder"]) for r in rows) if p not in self.bindings()]

    def bindings(self) -> dict[str | int, str | int]:
        return {json.loads(r["placeholder"]): json.loads(r["real"]) for r in self._all("SELECT * FROM ids")}


def substitute(value, bindings: dict):
    """Replace placeholders anywhere in a JSON value, also inside longer text."""
    if isinstance(value, dict):
        return {k: substitute(v, bindings) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, bindings) for v in value]
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        if value in bindings:
            return bindings[value]
        if isinstance(value, str):
            # Longest first, so draft-lead-12 is not taken for draft-lead-1.
            for placeholder in sorted(map(str, bindings), key=len, reverse=True):
                if placeholder in value:
                    real = next(v for k, v in bindings.items() if str(k) == placeholder)
                    value = value.replace(placeholder, str(real))
    return value


def mentions(value, placeholder: str | int) -> bool:
    return substitute(value, {placeholder: None if isinstance(placeholder, int) else ""}) != value


def digest(ops: list[Op]) -> str:
    """Names exactly this set of changes, so an approval cannot cover a later one."""
    facts = [[o.id, o.tool, o.args, o.base] for o in ops]
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()[:12]
