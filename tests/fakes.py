"""Stand-ins for Postgres and Gmail, shared by the tests. Nothing here opens a socket. Fully annotated and checked by
mypy (pyproject.toml), like access.py and izdb.py."""
import re
import types
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Literal, Self

Row = tuple[Any, ...]
Params = Sequence[Any] | None
# what Db.on() answers with: fixed rows, or a function of the statement's parameters that returns them
Rows = Iterable[Row] | Callable[[Any], Iterable[Row] | None] | None
FilterRow = tuple[str, str, str, str, str]   # account, filter id, address, kind, source


class Result:
    def __init__(self, rows: Iterable[Row] | None) -> None:
        self.rows: list[Row] = list(rows or [])

    def fetchall(self) -> list[Row]:
        return list(self.rows)

    def fetchone(self) -> Row | None:
        return self.rows[0] if self.rows else None


class Db:
    """core.db() stand-in. Keeps unified.filter, unified.protected and unified.sender_seen in memory; any other statement is answered by
    the first handler whose text occurs in the SQL (`on("FROM unified.msg", rows_or_function)`), else with no rows.
    Every statement is kept in .sql as (text, params)."""

    def __init__(self) -> None:
        self.sql: list[tuple[str, Params]] = []
        self.handlers: list[tuple[str, Rows]] = []
        self.filters: list[FilterRow] = []
        self.protected: set[str] = set()
        self.commits, self.open = 0, 0
        self.seen: dict[tuple[str, str], str | None] = {}   # unified.sender_seen: (account, message id) -> sender read from Gmail (None: could not)

    def on(self, text: str, rows: Rows) -> Self:
        self.handlers.insert(0, (text, rows))
        return self

    def __call__(self) -> Self:
        return self

    def __enter__(self) -> Self:
        self.open += 1   # how many `with db()` blocks (connections, transactions) are open right now
        return self

    def __exit__(self, *a: object) -> Literal[False]:
        self.open -= 1
        return False

    def cursor(self) -> Self:
        return self

    def commit(self) -> None:
        self.commits += 1

    def executemany(self, sql: str, rows: Iterable[Params]) -> None:
        for r in rows:
            self.execute(sql, r)

    def said(self, text: str) -> list[tuple[str, Params]]:
        return [(s, p) for s, p in self.sql if text in s]

    def execute(self, sql: str, params: Params = None) -> Result:
        self.sql.append((sql, params))
        for text, rows in self.handlers:
            if text in sql:
                return Result(rows(params) if callable(rows) else rows)
        p: Sequence[Any] = params or ()
        if "INSERT INTO unified.filter" in sql:
            acc, fid, addr, kind = p[:4]
            source = p[4] if len(p) > 4 else "adopted"
            if not any(f[0] == acc and f[1] == fid for f in self.filters):
                self.filters.append((acc, fid, addr, kind, source))
        elif "DELETE FROM unified.filter" in sql:
            self.filters = [f for f in self.filters if not (f[0] == p[0] and f[1] == p[1])]
        elif "FROM unified.filter" in sql:
            rows = [f for f in self.filters if "account_id = %s" not in sql or f[0] == p[0]]
            if "kind = ANY" in sql:
                rows = [f for f in rows if f[3] in p[1]]
            if "SELECT filter_id, addr" in sql:
                return Result([(f[1], f[2]) for f in rows])
            if "SELECT filter_id" in sql:
                return Result([(f[1],) for f in rows])
            if "SELECT DISTINCT account_id" in sql:
                return Result(sorted({(f[0],) for f in self.filters if f[2] == p[0]}))
        elif "INSERT INTO unified.sender_seen" in sql:
            self.seen[(p[0], p[1])] = p[2]
        elif "SELECT DISTINCT account_id FROM unified.sender_seen" in sql:
            return Result(sorted({(a,) for (a, _), frm in self.seen.items() if frm == p[0] and a in p[1]}))
        elif "SELECT id, from_addr FROM unified.sender_seen" in sql:
            return Result([(i, self.seen[(p[0], i)]) for i in p[1] if (p[0], i) in self.seen])
        elif "SELECT key FROM unified.protected" in sql:
            return Result([(k,) for k in sorted(self.protected)])
        elif "INSERT INTO unified.protected" in sql:
            self.protected.add(p[0])
        elif "DELETE FROM unified.protected" in sql:
            self.protected.discard(p[0])
        return Result([])


class Gmail:
    """core.gmail() stand-in for one or more accounts: Gmail filters (create / list / delete), message searches
    answered from .found ({substring of the decoded query: [ids]}), and every changing call kept in .calls."""

    def __init__(self) -> None:
        self.filters: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, str, str, Any]] = []   # (account, path, method, body)
        self.found: dict[str, list[str]] = {}
        self.n = 0
        self.labels = {"Quarantine": "Label_Q"}
        self.meta: dict[str, str] = {}  # message id -> From header, for metadata reads
        self.msg_labels: dict[str, list[str]] = {}  # message id -> labelIds, for metadata reads (default none)
        self.reads: list[str] = []  # every GET path, in order
        self.inbox: set[str] | list[str] | None = None  # ids in the inbox, for in:inbox / -in:inbox searches; None: everything found is in the inbox

    def changes(self, part: str = "") -> list[tuple[str, str, str, Any]]:
        return [c for c in self.calls if part in c[1]]

    def __call__(self, account_id: str, path: str, method: str = "GET", body: Any = None,
                 retry: bool = True) -> dict[str, Any]:
        import urllib.parse
        acc = account_id   # named as core.gmail names it (tests/test_fakes.py holds the two to one signature)
        if method != "GET":
            self.calls.append((acc, path, method, body))
        else:
            self.reads.append(path)
        fl = self.filters.setdefault(acc, [])
        if path == "/settings/filters" and method == "GET":
            return {"filter": [dict(f) for f in fl]}
        if path == "/settings/filters" and method == "POST":
            if any(f["criteria"] == body["criteria"] and f["action"] == body["action"] for f in fl):
                raise RuntimeError("Gmail POST /settings/filters: 400 Filter already exists")
            self.n += 1
            f = {"id": f"F{self.n}", **body}
            fl.append(f)
            return dict(f)
        if path.startswith("/settings/filters/") and method == "DELETE":
            fid = path.rsplit("/", 1)[-1]
            if not any(f["id"] == fid for f in fl):
                raise RuntimeError(f"Gmail DELETE {path}: 404 Not Found")
            self.filters[acc] = [f for f in fl if f["id"] != fid]
            return {}
        if path.startswith("/labels") and method == "GET":
            return {"labels": [{"id": i, "name": n, "type": "user"} for n, i in self.labels.items()]}
        if path.startswith("/messages?"):
            q = urllib.parse.unquote(path)
            for part, ids in self.found.items():
                if part in q:
                    if self.inbox is None and "-in:inbox" in q:
                        ids = []
                    elif self.inbox is not None and "-in:inbox" in q:
                        ids = [i for i in ids if i not in self.inbox]
                    elif self.inbox is not None and re.search(r"(^|\s)in:inbox", q):
                        ids = [i for i in ids if i in self.inbox]
                    return {"messages": [{"id": i} for i in ids]}
            return {}
        m = re.match(r"/messages/([^/?]+)\?", path)
        if m:
            if m.group(1) not in self.meta:
                raise RuntimeError(f"Gmail GET /messages/{m.group(1)}: 404 Not Found")
            return {"id": m.group(1), "threadId": "t", "labelIds": list(self.msg_labels.get(m.group(1), [])),
                    "internalDate": "0",
                    "payload": {"headers": [{"name": "From", "value": self.meta[m.group(1)]}]}}
        return {}


class Accounts:
    def __init__(self, *emails: str) -> None:
        self.accs: list[dict[str, Any]] = [{"id": f"acc{i + 1}", "email": e, "name": e, "master": i == 0} for i, e in enumerate(emails)]

    def list(self) -> list[dict[str, Any]]:
        return [dict(a) for a in self.accs]

    def master(self) -> dict[str, Any]:
        return dict(self.accs[0])

    def row(self, account_id: str) -> dict[str, Any]:
        for a in self.accs:
            if a["id"] == account_id:
                return a
        raise KeyError("unknown account")   # as core.Accounts.row: app.py answers it with 400

    def email(self, account_id: str) -> str:
        return str(self.row(account_id)["email"])


class Patched:
    """with Patched(module, name=value, ...): set module attributes, restore them on exit."""

    def __init__(self, module: types.ModuleType | object, **names: Any) -> None:
        self.module, self.names = module, names
        self.old: dict[str, Any] = {}

    def __enter__(self) -> Self:
        for k, v in self.names.items():
            self.old[k] = getattr(self.module, k)
            setattr(self.module, k, v)
        return self

    def __exit__(self, *a: object) -> Literal[False]:
        for k, v in self.old.items():
            setattr(self.module, k, v)
        return False
