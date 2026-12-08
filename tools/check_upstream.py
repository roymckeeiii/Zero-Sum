"""Compare two Inbox Zero releases in the parts Zero Sum depends on.

  python3 tools/check_upstream.py                 # supported version (inbox-zero.version) vs the latest release
  python3 tools/check_upstream.py v2.25.8 v2.26.0

Prints, per watched item, "same" or a unified diff, and exits 0 when nothing Zero Sum depends on changed (bump
inbox-zero.version and you are done), 1 when something did (adapt Zero Sum first), 2 on errors. Watched:
- the columns Zero Sum reads or writes in Inbox Zero's Prisma models, their model-level attributes (@@unique, @@map)
  and the enum values it uses: exactly the contract declared in izdb.py (VERSIONED columns included: a release
  that adds or drops one shows up), not the whole models, so a new upstream
  column that Zero Sum never touches is not reported;
- apps/web/utils/encryption.ts (how Google tokens are encrypted);
- the environment variable names apps/web/env.ts accepts (deployments set some of them);
- the services, network and scheduled endpoints in docker-compose.yml (the compose add-on joins them).
Only public data is used: git tags (git ls-remote) and raw files from raw.githubusercontent.com.
"""
import difflib, os, re, sys, urllib.request
from collections.abc import Sequence

REPO = os.environ.get("INBOX_ZERO_REPO", "elie222/inbox-zero")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import izdb  # noqa: E402 - the one declared list of upstream tables, columns and enums


def get(url: str) -> str:
    headers = {"User-Agent": "zero-sum-upstream-check"}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        data: bytes = r.read()
    return data.decode("utf-8", "replace")


def raw(tag: str, path: str) -> str:
    return get(f"https://raw.githubusercontent.com/{REPO}/{tag}/{path}")


def latest_release() -> str:
    """Highest vX.Y.Z tag, read with `git ls-remote` (no API rate limit; works through restrictive proxies)."""
    import subprocess
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", f"https://github.com/{REPO}.git"],
                         capture_output=True, text=True, timeout=60, check=True).stdout
    tags: list[str] = re.findall(r"refs/tags/(v\d+\.\d+\.\d+)$", out, re.M)
    return max(tags, key=lambda t: tuple(map(int, t[1:].split("."))))


def block(schema: str, kind: str, name: str) -> str:
    m = re.search(rf"^{kind} {name} \{{.*?^\}}", schema, re.S | re.M)
    return m.group(0) if m else f"({kind} {name} not found)"


def model_contract(schema: str, model: str, columns: Sequence[str]) -> str:
    """The parts of a Prisma model Zero Sum depends on: the definition line of each used column (found by field name
    or by its @map name) and the model-level @@ attributes (unique constraints back ON CONFLICT, @@map the table name)."""
    blk = block(schema, "model", model)
    if blk.startswith("("):
        return blk
    lines = [re.sub(r"\s+", " ", ln.split("//")[0]).strip() for ln in blk.splitlines()[1:-1]]
    out = []
    for col in columns:
        hit = [ln for ln in lines if re.match(rf"{re.escape(col)}\s", ln) or re.search(rf'@map\("{re.escape(col)}"\)', ln)]
        out.append(hit[0] if hit else f"(column {col} not found)")
    return "\n".join(out + sorted(ln for ln in lines if ln.startswith("@@unique") or ln.startswith("@@map")))


def enum_contract(schema: str, name: str, values: Sequence[str]) -> str:
    """An enum Zero Sum uses: that it exists, and whether each value Zero Sum names is still there."""
    blk = block(schema, "enum", name)
    if blk.startswith("("):
        return blk
    have = {ln.split("//")[0].strip().split(" ")[0] for ln in blk.splitlines()[1:-1]}
    return "\n".join([f"enum {name}"] + [f"{v}: {'present' if v in have else 'MISSING'}" for v in values])


def env_names(src: str) -> str:
    return "\n".join(sorted(set(re.findall(r"^\s{2,}([A-Z][A-Z0-9_]+):\s*z\.", src, re.M))))


def compose_shape(src: str) -> str:
    keep = []
    for line in src.splitlines():
        s = line.rstrip()
        if re.match(r"^  [a-z][a-z0-9-]*:$", s) or re.match(r"^networks:|^  inbox-zero-network:", s):
            keep.append(s)
        keep += [f"endpoint {u}" for u in re.findall(r"http://web:3000(/api/[A-Za-z0-9/_-]+)", s)]
    return "\n".join(sorted(set(keep)))


def watched(tag: str) -> dict[str, str]:
    schema = raw(tag, "apps/web/prisma/schema.prisma")
    items = {f"model {m} (columns Zero Sum uses)": model_contract(schema, m, cols + izdb.VERSIONED.get(m, []))
             for m, cols in izdb.TABLES.items()}
    items.update({f"enum {e}": enum_contract(schema, e, vals) for e, vals in izdb.ENUMS.items()})
    items["utils/encryption.ts"] = raw(tag, "apps/web/utils/encryption.ts")
    items["env.ts variable names"] = env_names(raw(tag, "apps/web/env.ts"))
    items["docker-compose services/endpoints"] = compose_shape(raw(tag, "docker-compose.yml"))
    return items


def main(argv: Sequence[str]) -> int:
    try:
        if len(argv) > 1:
            old = argv[1]
        else:
            with open(os.path.join(HERE, "inbox-zero.version"), encoding="utf-8") as f:
                old = f.read().strip()
        new = argv[2] if len(argv) > 2 else latest_release()
        if old == new:
            print(f"up to date: {old}")
            return 0
        a, b = watched(old), watched(new)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 2
    changed = 0
    print(f"Inbox Zero {old} -> {new}")
    for k in a:
        if a[k] == b[k]:
            print(f"  same     {k}")
            continue
        changed += 1
        print(f"  CHANGED  {k}")
        for line in difflib.unified_diff(a[k].splitlines(), b[k].splitlines(), old, new, lineterm="", n=1):
            print(f"    {line}")
    print(f"{changed} watched item(s) changed" if changed else "nothing Zero Sum depends on changed: bump inbox-zero.version")
    return 1 if changed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
