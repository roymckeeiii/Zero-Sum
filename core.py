"""Shared plumbing for Zero Sum: Inbox Zero DB access, token decryption, Google token refresh, Gmail API calls.

Tokens: Inbox Zero stores Account.access_token / refresh_token encrypted by apps/web/utils/encryption.ts (v2.25.8):
AES-256-GCM, key = scrypt(EMAIL_ENCRYPT_SECRET, EMAIL_ENCRYPT_SALT, 32) with Node's defaults (N=16384, r=8, p=1),
stored as hex IV(16) + tag(16) + ciphertext. Refreshed access tokens are kept in memory only: this app never writes
the Account table, so it cannot break Inbox Zero's own logins.
"""
import hashlib, json, os, random, re, secrets, string, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from types import TracebackType
from collections.abc import Callable
from typing import Any, Literal, overload

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
MASTER = os.environ.get("MASTER_EMAIL", "").strip().lower()  # whose rules are copied to the others; empty = no rule sync
# Optional tenant scope: Inbox Zero user ids and/or login e-mails whose linked mailboxes this app may use. Empty (the
# default) = every Google mailbox in the database, as before: fine when the Inbox Zero instance has one user.
OWNERS = [x.strip() for x in os.environ.get("ACCOUNT_OWNERS", "").split(",") if x.strip()]
POOL = ThreadPoolExecutor(max_workers=24)


@overload
def env_number(name: str, default: int, low: int, high: int) -> int: ...
@overload
def env_number(name: str, default: float, low: float, high: float, kind: type[float]) -> float: ...
def env_number(name: str, default: float, low: float, high: float, kind: type[float] = int) -> float:
    """A number setting from the environment (unset or empty: `default`), from `low` to `high`. Anything else (not a
    number, NaN, infinity, out of range) stops the app at start with a sentence naming the setting: a zero or negative
    interval ran a job in a tight loop, a zero Gmail rate divided by zero on every call, and a SENDER_WAIT of -1 made
    a busy sender's action wait forever. Every number setting is read through here."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value: float | None = kind(raw)
    except (ValueError, OverflowError):
        value = None
    if value is None or value != value or not low <= value <= high:   # value != value: NaN
        what = "a whole number" if kind is int else "a number"
        raise SystemExit(f"zero-sum: {name} must be {what} from {low} to {high}, not {raw[:40]!r}")
    return value
_key: bytes | None = None


class _Pool:
    """Postgres connections for this app, reused instead of opened per call: the database (and its max_connections)
    is shared with Inbox Zero, whose own pool must never be starved. `with db() as c:` keeps psycopg's contract: the
    block is one transaction, committed when it ends, rolled back on an exception; the connection then goes back to
    the pool instead of being closed.

    - At most DB_POOL_SIZE (default 10) idle connections are kept; one coming back to a full pool is closed.
    - A `with db()` in a thread that holds no connection yet waits (up to WAIT seconds) while DB_POOL_SIZE are in use.
      A nested one (a log line written inside a transaction) never waits, so nesting cannot deadlock, and it gets its
      own connection: the inner block never commits the outer one. After WAIT the caller is served anyway.
    - A broken connection is never handed out or kept: one psycopg reports closed or broken is dropped, and one idle
      for more than PING_AFTER seconds is checked with SELECT 1 first (Postgres restarted, an idle timeout) and
      replaced by a fresh one if that fails. One that breaks mid-block raises there, as before, and is dropped."""
    PING_AFTER, WAIT = 30.0, 10.0

    def __init__(self, size: int | None = None) -> None:
        self.size = env_number("DB_POOL_SIZE", 10, 1, 1000) if size is None else max(1, int(size))
        self.lock, self.busy = threading.Lock(), 0
        self.idle: list[tuple[Any, float]] = []   # (connection, when it came back)
        self.free = threading.Condition(self.lock)
        self.local = threading.local()   # .depth: connections this thread holds right now

    def _open(self) -> Any:
        return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10, autocommit=False)

    @staticmethod
    def _bad(conn: Any) -> bool:
        return bool(conn.closed or conn.broken)

    def _drop(self, conn: Any) -> None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - it is going away anyway
            pass

    def get(self) -> Any:
        depth = getattr(self.local, "depth", 0)
        with self.lock:
            if depth == 0:   # a thread's first connection waits its turn; a nested one never does
                end = time.monotonic() + self.WAIT
                while self.busy >= self.size and time.monotonic() < end:
                    self.free.wait(max(0.0, end - time.monotonic()))
            self.busy += 1
            conn, at = self.idle.pop() if self.idle else (None, 0.0)
        self.local.depth = depth + 1
        try:
            if conn is not None and not self._bad(conn) and time.monotonic() - at > self.PING_AFTER:
                try:
                    conn.execute("SELECT 1")
                    conn.rollback()
                except psycopg.Error:
                    self._drop(conn)
                    conn = None
            if conn is None or self._bad(conn):
                if conn is not None:
                    self._drop(conn)
                conn = self._open()
            return conn
        except BaseException:
            self._release()
            raise

    def _release(self) -> None:
        self.local.depth = max(0, getattr(self.local, "depth", 1) - 1)
        with self.lock:
            self.busy = max(0, self.busy - 1)
            self.free.notify()

    def put(self, conn: Any) -> None:
        keep = False
        try:
            keep = not self._bad(conn) and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        except Exception:  # noqa: BLE001
            keep = False
        with self.lock:
            if keep and len(self.idle) < self.size:
                self.idle.append((conn, time.monotonic()))
                conn = None
        if conn is not None:
            self._drop(conn)
        self._release()

    def close_all(self) -> None:
        with self.lock:
            idle, self.idle = self.idle, []
        for conn, _ in idle:
            self._drop(conn)


class _Checkout:
    """What db() returns: `with db() as c` gives a pooled psycopg connection, one transaction per block."""
    __slots__ = ("conn",)

    def __enter__(self) -> Any:
        self.conn = POOL_DB.get()
        return self.conn

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None,
                 tb: TracebackType | None) -> Literal[False]:
        conn, self.conn = self.conn, None
        try:
            if kind is None:
                conn.commit()
            elif not POOL_DB._bad(conn):
                conn.rollback()
        except BaseException:
            POOL_DB._drop(conn)   # a failed commit or rollback: this connection is not reused
            POOL_DB._release()
            if kind is None:
                raise
            return False
        POOL_DB.put(conn)
        return False


POOL_DB = _Pool()


def db() -> _Checkout:
    return _Checkout()


def new_id() -> str:
    """cuid-like id (Inbox Zero uses cuid(); any unique text works for its text primary keys)."""
    return "c" + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(24))


def key() -> bytes:
    global _key
    if _key is None:
        _key = hashlib.scrypt(os.environ["EMAIL_ENCRYPT_SECRET"].encode(), salt=os.environ["EMAIL_ENCRYPT_SALT"].encode(),
                              n=16384, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)
    return _key


def decrypt(value: str | None) -> str | None:
    """Inbox Zero token: "v1:<hex>" (v2.30+, versioned keys; only v1 exists), legacy "<hex>", or plaintext."""
    if not value:
        return None
    m = re.fullmatch(r"v(\d+):([0-9a-fA-F]+)", value)
    if m:
        if m.group(1) != "1":
            raise ValueError(f"unknown Inbox Zero encryption version v{m.group(1)}: update Zero Sum")
        value = m.group(2)
    try:
        b = bytes.fromhex(value)
    except ValueError:
        return value if re.match(r"^(ya29\.|1//)", value) else None  # an unencrypted token
    try:
        return AESGCM(key()).decrypt(b[:16], b[32:] + b[16:32], None).decode()
    except Exception:  # noqa: BLE001 - wrong key / corrupted value
        return None


def accounts_query(owners: list[str] | None = None) -> tuple[str, tuple[list[str], ...]]:
    """(sql, params) for the one query that decides which mailboxes exist for this app."""
    owners = OWNERS if owners is None else owners
    sql = ('SELECT ea.id, ea.email, ea.name, a.access_token, a.refresh_token, a.expires_at '
           'FROM "EmailAccount" ea JOIN "Account" a ON a.id = ea."accountId" WHERE a.provider = \'google\'')
    params: tuple[list[str], ...] = ()
    if owners:
        sql += (' AND (ea."userId" = ANY(%s) OR ea."userId" IN '
                '(SELECT u.id FROM "User" u WHERE lower(u.email) = ANY(%s)))')
        params = ([o for o in owners if "@" not in o], [o.lower() for o in owners if "@" in o])
    return sql + " ORDER BY ea.email", params


class Accounts:
    """The linked Gmail accounts (EmailAccount + its Google Account row), cached for a minute."""

    def __init__(self) -> None:
        self.lock, self.at = threading.Lock(), 0.0
        self.rows: list[dict[str, Any]] = []
        self.tokens: dict[str, tuple[str, float]] = {}   # account id -> (access token, when it expires)
        self.refreshing: dict[str, threading.Lock] = {}   # account id -> its refresh lock
        self.refreshed: dict[str, float] = {}   # account id -> when its token was last refreshed

    def _load(self) -> None:
        with self.lock:
            if time.time() - self.at > 60:
                with db() as c:
                    self.rows = [dict(zip(("id", "email", "name", "access", "refresh", "expires"), r))
                                 for r in c.execute(*accounts_query()).fetchall()]
                self.at = time.time()

    def list(self) -> list[dict[str, Any]]:
        self._load()
        return [{"id": r["id"], "email": r["email"], "name": r["name"], "master": r["email"].lower() == MASTER}
                for r in self.rows]

    def master(self) -> dict[str, Any] | None:
        return next((a for a in self.list() if a["master"]), None)

    def row(self, account_id: str) -> dict[str, Any]:
        self._load()
        for r in self.rows:
            if r["id"] == account_id:
                return r
        raise KeyError("unknown account")

    def email(self, account_id: str) -> str:
        email: str = self.row(account_id)["email"]
        return email

    FORCE_MIN = 10   # seconds: a forced refresh right after another one hands out that one's fresh token

    def token(self, account_id: str, force: bool = False) -> str:
        """A Google access token for the account. One refresh per account at a time: requests that find it expired
        together (the collector reads 8 messages at once), or get a 401 together (`force`), wait for that one refresh
        and share its token, instead of each asking Google."""
        with self.lock:
            lock = self.refreshing.setdefault(account_id, threading.Lock())
        with lock:
            return self._token(account_id, force)

    def _token(self, account_id: str, force: bool) -> str:
        r = self.row(account_id)
        tok: str | None
        tok, exp = self.tokens.get(account_id, (None, 0.0))
        if force and tok and time.time() - self.refreshed.get(account_id, 0) < self.FORCE_MIN:
            return tok
        if tok and exp > time.time() + 60 and not force:
            return tok
        if not force and r["expires"] and r["expires"].timestamp() > time.time() + 120:
            tok = decrypt(r["access"])
            if tok:
                self.tokens[account_id] = (tok, r["expires"].timestamp())
                return tok
        refresh = decrypt(r["refresh"])
        if not refresh:
            raise PermissionError(f"no usable Google login for {r['email']}: re-link it in Inbox Zero")
        body = urllib.parse.urlencode({"client_id": os.environ["GOOGLE_CLIENT_ID"],
                                       "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
                                       "refresh_token": refresh, "grant_type": "refresh_token"}).encode()
        try:
            with urllib.request.urlopen("https://oauth2.googleapis.com/token", body, timeout=20) as resp:
                d = json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:   # Google busy: nothing is wrong with the login, try again later
                raise RuntimeError(f"Google's sign-in service is busy ({e.code}) for {r['email']}: trying again later") from None
            raise PermissionError(f"Google refused the login for {r['email']} ({e.code}): re-link it in Inbox Zero") from None
        except ValueError:   # not JSON
            d = None
        if not isinstance(d, dict) or not isinstance(d.get("access_token"), str) or not d["access_token"]:
            raise PermissionError(f"Google answered the login refresh for {r['email']} without a token: re-link it in "
                                  "Inbox Zero if this keeps happening")
        try:
            life = int(d.get("expires_in", 3600))
        except (TypeError, ValueError):
            life = 3600
        tok = d["access_token"]
        self.tokens[account_id] = (tok, time.time() + life)
        self.refreshed[account_id] = time.time()
        return tok


ACC = Accounts()


class Bucket:
    """Per-account token bucket in Gmail quota units. Gmail allows 15,000 units per user per minute (250/s), and
    Inbox Zero spends from the same per-user quota, so this keeps well below: GMAIL_UNITS_PER_SEC (default 50)."""
    RATE = env_number("GMAIL_UNITS_PER_SEC", 50.0, 0.01, 10000.0, float)
    # the clock, as attributes so a test can give one bucket a virtual clock instead of waiting in real time
    now: Callable[[], float] = staticmethod(time.monotonic)
    sleep: Callable[[float], None] = staticmethod(time.sleep)

    def __init__(self) -> None:
        self.lock, self.tokens, self.at = threading.Lock(), self.RATE * 5, self.now()
        self.spare_after = 0.0   # spare() lets no other caller go before this (monotonic seconds)

    def take(self, cost: float) -> None:
        cost = min(cost, self.RATE * 5)   # dearer than a full bucket (a low GMAIL_UNITS_PER_SEC): wait for it to fill
        while True:
            with self.lock:
                now = self.now()
                self.tokens = min(self.RATE * 5, self.tokens + (now - self.at) * self.RATE)
                self.at = now
                if self.tokens >= cost:
                    self.tokens -= cost
                    return
                wait = (cost - self.tokens) / self.RATE
            self.sleep(wait)

    def spare(self, timeout: float, cost: float = 0) -> bool:
        """Wait until the bucket is at least half full, i.e. nothing else is spending this account's quota right now,
        and take nothing. True when it is, False after `timeout` seconds. `cost` is about how many units the caller
        spends next: no other spare() caller is let go until the bucket has had time to earn them back (cost / RATE
        seconds), so several jobs waiting on the same account start one after another, not all at once.
        Background work calls this before each small step, so it only starts a step while the quota is idle. Nothing
        is reserved: a request (or the collector) starting during that step shares the bucket with it for those few
        seconds."""
        end = self.now() + timeout
        while True:
            with self.lock:
                now = self.now()
                self.tokens = min(self.RATE * 5, self.tokens + (now - self.at) * self.RATE)
                self.at = now
                if self.tokens >= self.RATE * 2.5 and now >= self.spare_after:
                    self.spare_after = now + cost / self.RATE
                    return True
                wait = max((self.RATE * 2.5 - self.tokens) / self.RATE, self.spare_after - now)
            left = end - self.now()
            if left <= 0:
                return False
            self.sleep(min(wait + random.uniform(0.1, 0.5), left))   # spread out: waiters do not all wake together


_buckets: dict[str, Bucket] = {}
_bucket_lock = threading.Lock()


def gmail_spare(account_id: str, timeout: float = 300, cost: float = 0) -> bool:
    """Bucket.spare for one account: wait until its Gmail quota is not being used by anything else."""
    with _bucket_lock:
        bucket = _buckets.setdefault(account_id, Bucket())
    return bucket.spare(timeout, cost)


def _cost(method: str, path: str) -> int:
    """Approximate Gmail API quota units (developers.google.com/gmail/api/reference/quota)."""
    p = path.split("?")[0]
    if "batchModify" in p:
        return 50
    if p.startswith("/labels"):
        return 1 if method == "GET" else 5
    if method == "POST":
        return 10
    return 5


def _idempotent(method: str, path: str) -> bool:
    """Can this request be sent twice with the same result as once?"""
    return method in ("GET", "PUT", "DELETE") or path.split("?")[0].rsplit("/", 1)[-1] in (
        "batchModify", "modify", "trash", "untrash")


class GmailError(RuntimeError):
    """Gmail refused a request. `retried`: the answer came to a repeat of a try that may already have been applied."""
    retried = False


def gmail(account_id: str, path: str, method: str = "GET", body: object = None, retry: bool = True) -> dict[str, Any]:
    with _bucket_lock:
        bucket = _buckets.setdefault(account_id, Bucket())
    req = urllib.request.Request(GMAIL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {ACC.token(account_id, force=not retry)}",
                                          "Content-Type": "application/json"})
    maybe_applied = False   # an earlier try got an answer that does not say whether Gmail did the work
    attempt, refreshed = 0, not retry
    while True:
        bucket.take(_cost(method, path))
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                answer: dict[str, Any] = json.loads(raw) if raw else {}   # Gmail answers with an object
                return answer
        except urllib.error.HTTPError as e:
            if e.code == 401 and not refreshed:
                # asked again here with a fresh token, so what the earlier tries may have done (maybe_applied) is kept
                refreshed = True
                req.add_header("Authorization", f"Bearer {ACC.token(account_id, force=True)}")
                continue
            detail = e.read()[:300].decode("utf-8", "replace")
            low = detail.lower()
            limited = e.code == 429 or (e.code == 403 and ("ratelimit" in low.replace(" ", "") or "quota exceeded" in low))
            # 502 / 504: a gateway gave up, but Gmail may have done the work: asked again only when doing it twice is
            # harmless (a read, a label change); a new filter or label would be made twice, or fail as "exists"
            busy = e.code in (500, 503) or (e.code in (502, 504) and _idempotent(method, path))
            if (limited or busy) and attempt < 5:  # quota is per minute: back off up to a minute
                # a rate limit is a refusal (nothing was done); a 5xx may come after the work was done
                maybe_applied = maybe_applied or busy
                time.sleep(min(60, 4 * 2 ** attempt) if limited else 2 ** attempt)
                attempt += 1
                continue
            err = GmailError(f"Gmail {method} {path.split('?')[0]}: {e.code} {detail}")
            err.retried = maybe_applied   # this answer came to a repeat of a try that may have been applied
            raise err from None
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            # no answer at all (reset, timeout, DNS): a read is simply asked again; a change is not, since Gmail may
            # have applied it before the connection dropped, and the caller decides what to do about that
            if method == "GET" and attempt < 5:
                time.sleep(2 ** attempt)
                attempt += 1
                continue
            raise


def record_id(value: object) -> int:
    """The id of one stored row (a journal entry, a rule backup) as a request sends it: a whole number, or its digits
    as text. Anything else (true, a list, null, 7.5) is a bad request, raised as ValueError (400), never a server error
    or a different row (int(true) is 1)."""
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 2 ** 63:
        raise ValueError("bad id")
    return value


def gmail_list(account_id: str, path: str, key_: str, limit: int) -> list[Any]:
    """Page through a Gmail list endpoint (messages, threads) up to `limit` items."""
    out: list[Any] = []
    token = None
    sep = "&" if "?" in path else "?"
    while len(out) < limit:
        p = f"{path}{sep}maxResults={min(500, limit - len(out))}" + (f"&pageToken={urllib.parse.quote(token, safe='')}" if token else "")
        d = gmail(account_id, p)
        out += d.get(key_, [])
        token = d.get("nextPageToken")
        if not token:
            break
    return out


_labels: dict[str, tuple[float, dict[str, str]]] = {}   # account id -> (when read, {label id: name})


def labels(account_id: str, fresh: bool = False) -> dict[str, str]:
    """{label id: name} for the account's user labels, cached 10 min."""
    m: dict[str, str] | None
    t, m = _labels.get(account_id, (0.0, None))
    if fresh or m is None or time.time() - t > 600:
        m = {l["id"]: l["name"] for l in gmail(account_id, "/labels").get("labels", []) if l.get("type") == "user"}
        _labels[account_id] = (time.time(), m)
    return m


@overload
def label_id(account_id: str, name: str, create: Literal[True] = True) -> str: ...
@overload
def label_id(account_id: str, name: str, create: bool) -> str | None: ...
def label_id(account_id: str, name: str, create: bool = True) -> str | None:
    """Gmail label id for `name` in this account; creates the label when missing (nested names like A/B work)."""
    for lid, n in labels(account_id).items():
        if n.lower() == name.lower():
            return lid
    for lid, n in labels(account_id, fresh=True).items():
        if n.lower() == name.lower():
            return lid
    if not create:
        return None
    try:
        d = gmail(account_id, "/labels", "POST", {"name": name, "labelListVisibility": "labelShow",
                                                   "messageListVisibility": "show"})
    except RuntimeError as e:   # made meanwhile (or by a first try whose answer was lost): use that one
        if ": 409 " not in str(e) and "exists" not in str(e).lower():
            raise
        found = [lid for lid, n in labels(account_id, fresh=True).items() if n.lower() == name.lower()]
        if not found:
            raise
        return found[0]
    labels(account_id, fresh=True)
    made: str = d["id"]
    return made


def pg_text(value: object, limit: int | None = None) -> str:
    """Text from a message (a header, the preview) as Postgres can store it: NUL removed (a text column cannot hold
    one) and lone surrogates replaced (not encodable as UTF-8), cut to `limit` characters. Either failed the whole
    INSERT, and a batch that fails on every run stops the collector there for good."""
    s = re.sub(r"[\ud800-\udfff]", "\ufffd", str(value or "").replace("\x00", ""))
    return s[:limit] if limit is not None else s


def header(headers: list[dict[str, Any]], name: str) -> str:
    for h in headers:
        if h["name"].lower() == name:
            value: str = h["value"]
            return value
    return ""


# The "unified" schema itself is created (owned by this app's role) by the setup script: the role has no CREATE right on
# the database, and CREATE SCHEMA IF NOT EXISTS checks that right even when the schema exists.
SCHEMA = """
CREATE TABLE IF NOT EXISTS unified.rule_map (
  master_rule_id text NOT NULL, account_id text NOT NULL, target_rule_id text NOT NULL,
  hash text NOT NULL, synced_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (master_rule_id, account_id));
CREATE TABLE IF NOT EXISTS unified.rule_include (
  master_rule_id text NOT NULL, account_id text NOT NULL, PRIMARY KEY (master_rule_id, account_id));
ALTER TABLE unified.rule_map ADD COLUMN IF NOT EXISTS adopted boolean NOT NULL DEFAULT false;
ALTER TABLE unified.rule_include ADD COLUMN IF NOT EXISTS outbound boolean NOT NULL DEFAULT false;
ALTER TABLE unified.rule_include ADD COLUMN IF NOT EXISTS outbound_key text;
CREATE TABLE IF NOT EXISTS unified.log (
  id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), kind text NOT NULL, account text, msg text NOT NULL);
CREATE TABLE IF NOT EXISTS unified.settings (k text PRIMARY KEY, v text NOT NULL);
CREATE TABLE IF NOT EXISTS unified.msg (
  account_id text NOT NULL, id text NOT NULL, thread_id text NOT NULL, ts timestamptz NOT NULL,
  from_addr text NOT NULL, from_name text, domain text NOT NULL, unread boolean NOT NULL, inbox boolean NOT NULL,
  unsub text, unsub_post boolean NOT NULL DEFAULT false, PRIMARY KEY (account_id, id));
CREATE INDEX IF NOT EXISTS msg_from ON unified.msg (from_addr);
ALTER TABLE unified.msg ADD COLUMN IF NOT EXISTS subject text;
ALTER TABLE unified.msg ADD COLUMN IF NOT EXISTS snippet text;
CREATE INDEX IF NOT EXISTS msg_ts ON unified.msg (ts);
CREATE TABLE IF NOT EXISTS unified.ai_plan (
  addr text PRIMARY KEY, plan jsonb NOT NULL, status text NOT NULL DEFAULT 'new', created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS unified.ai_sort (
  addr text PRIMARY KEY, rule text NOT NULL, action text NOT NULL, last_ts timestamptz, status text NOT NULL DEFAULT 'sorting',
  done int NOT NULL DEFAULT 0, total int NOT NULL DEFAULT 0, kept int NOT NULL DEFAULT 0, updated_at timestamptz NOT NULL DEFAULT now());
ALTER TABLE unified.ai_sort ADD COLUMN IF NOT EXISTS retries int NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS unified.ai_sorted (
  addr text NOT NULL, rule_key text NOT NULL, account_id text NOT NULL, id text NOT NULL,
  at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (account_id, id, rule_key));
CREATE TABLE IF NOT EXISTS unified.protected (
  key text PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS unified.action_log (
  id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), account_id text NOT NULL, note text NOT NULL DEFAULT '',
  add_labels text[] NOT NULL, remove_labels text[] NOT NULL, ids text[] NOT NULL, undone_at timestamptz);
ALTER TABLE unified.action_log ADD COLUMN IF NOT EXISTS undo_started_at timestamptz;
CREATE TABLE IF NOT EXISTS unified.rule_backup (
  id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), account_id text NOT NULL, rule_id text NOT NULL,
  reason text NOT NULL DEFAULT '', rule jsonb NOT NULL, actions jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS unified.filter (
  account_id text NOT NULL, filter_id text NOT NULL, addr text NOT NULL, kind text NOT NULL, source text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (account_id, filter_id));
CREATE INDEX IF NOT EXISTS filter_addr ON unified.filter (addr);
CREATE TABLE IF NOT EXISTS unified.sender_seen (
  account_id text NOT NULL, id text NOT NULL, from_addr text, seen_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (account_id, id));
CREATE INDEX IF NOT EXISTS sender_seen_from ON unified.sender_seen (from_addr);
CREATE TABLE IF NOT EXISTS unified.quarantine_archived (
  account_id text NOT NULL, id text NOT NULL, at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (account_id, id));
ALTER TABLE unified.quarantine_archived ADD COLUMN IF NOT EXISTS left_at timestamptz;
CREATE TABLE IF NOT EXISTS unified.protect_pending (
  key text NOT NULL, account_id text NOT NULL, error text, attempts int NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (key, account_id));
CREATE TABLE IF NOT EXISTS unified.collect_state (
  account_id text PRIMARY KEY, newest timestamptz, oldest timestamptz, backfill_done boolean NOT NULL DEFAULT false,
  updated_at timestamptz NOT NULL DEFAULT now(), error text);
"""


def init_schema() -> None:
    with db() as c:
        c.execute(SCHEMA)


def log(kind: str, msg: str, account: str | None = None) -> None:
    print(f"[{kind}] {account or '-'} {msg}", flush=True)
    try:
        with db() as c:
            c.execute("INSERT INTO unified.log (kind, account, msg) VALUES (%s, %s, %s)", (kind, account, msg[:2000]))
            c.execute("DELETE FROM unified.log WHERE at < now() - interval '30 days'")
    except Exception:  # noqa: BLE001 - logging must not break the caller
        pass


def setting(k: str, default: str | None = None) -> str | None:
    with db() as c:
        r = c.execute("SELECT v FROM unified.settings WHERE k = %s", (k,)).fetchone()
    value: str | None = r[0] if r else default
    return value


def set_setting(k: str, v: object) -> None:
    with db() as c:
        c.execute("INSERT INTO unified.settings (k, v) VALUES (%s, %s) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
                  (k, str(v)))
