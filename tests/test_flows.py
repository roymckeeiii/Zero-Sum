"""End-to-end flows through the real request handler (app.H on a loopback socket), with every outside service faked:
Cloudflare Access (a token signed with a test key), Gmail (a mailbox per account whose labels really change), the
database (the tables these flows use, in memory) and the AI provider (scripted answers). Nothing leaves the machine.

  1. sign in, read the inbox, apply a sender rule (Auto-archive) across two accounts, then Undo it from the Undo list;
  2. AI Cleanup: analyze, the plan it makes, apply it as an AI sort, then Undo what the sort moved.

Each step checks where the mail really is afterwards, not only what the endpoint answered."""
import base64, datetime, http.client, json, os, re, sys, threading, time, unittest, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402

import access, actions, ai, aisort, analytics, app, collector, core, gmailops, guard, inbox  # noqa: E402
from fakes import Accounts, Db, Patched, Result  # noqa: E402

ME, TWO, EVE = "me@x.com", "two@x.com", "eve@x.com"
SHOP, PAL, DECOY = "deals@shop.com", "friend@pal.org", "alerts@other.org"
TEAM, AUD = "t.cloudflareaccess.com", "AUD1"
NOW = int(time.time())


class Mailbox:
    """core.gmail() stand-in that keeps state: messages per account with label sets that batchModify and
    threads/modify really change, searched by the operators these flows use; user labels; filters. An operator the
    fake does not know fails the test instead of matching everything."""

    def __init__(self):
        self.box, self.filters, self.labels, self.n = {}, {}, {}, 0
        self.posts = []   # every changing call: (account, path, body)

    def add(self, acc, mid, sender, subject, labels=("INBOX",), age=0, thread=None):
        self.box.setdefault(acc, {})[mid] = {"from": sender, "subject": subject, "labels": set(labels),
                                             "ts": NOW - age, "thread": thread or "f" + mid, "snippet": subject.lower()}

    def where(self, acc, mid):
        return set(self.box[acc][mid]["labels"])

    def _user_labels(self, acc):
        return self.labels.setdefault(acc, {})

    def _term(self, acc, m, term):
        neg = term.startswith("-")
        term = term[1:] if neg else term
        if term.startswith("{") and term.endswith("}"):
            hit = any(self._term(acc, m, t) for t in term[1:-1].split())
        elif ":" in term:
            op, val = term.split(":", 1)
            val = val.strip('"').lower()
            labs = m["labels"]
            if op == "subject" and val.startswith("(") and val.endswith(")"):   # keep words: any, as whole words
                words = [w.strip('"') for w in re.findall(r'"[^"]*"|[^\s()]+', val[1:-1]) if w != "OR"]
                hit = any(re.search(rf"\b{re.escape(w)}\b", m["subject"].lower()) for w in words)
            elif op == "from":
                hit = val in m["from"].lower()   # Gmail's from: is a token match, not an exact address
            elif op == "in":
                hit = {"inbox": "INBOX" in labs, "trash": "TRASH" in labs, "spam": "SPAM" in labs,
                       "sent": "SENT" in labs, "drafts": "DRAFT" in labs, "chats": False}[val]
            elif op == "is":
                hit = {"starred": "STARRED" in labs, "unread": "UNREAD" in labs}[val]
            elif op == "label":
                hit = any(n.lower() == val and i in labs for i, n in self._user_labels(acc).items())
            elif op == "after":
                hit = m["ts"] > int(val)
            else:
                raise AssertionError(f"the fake Gmail does not know the search operator {op!r}")
        else:
            hit = term.lower() in m["subject"].lower()
        return hit != neg

    def search(self, acc, q, label_ids=(), spam_trash=False):
        terms = re.findall(r'-?\w+:"[^"]*"|-?\w+:\([^)]*\)|-?\{[^}]*\}|\S+', q or "")
        found = []
        for mid, m in self.box.get(acc, {}).items():
            if not spam_trash and m["labels"] & {"SPAM", "TRASH"} and not re.search(r"(^|[\s{])in:(trash|spam)", q or ""):
                continue
            if all(l in m["labels"] for l in label_ids) and all(self._term(acc, m, t) for t in terms):
                found.append(mid)
        return sorted(found, key=lambda i: -self.box[acc][i]["ts"])

    def _message(self, acc, mid):
        m = self.box.get(acc, {}).get(mid)
        if m is None:
            raise RuntimeError(f"Gmail GET /messages/{mid}: 404 Not Found")
        return {"id": mid, "threadId": m["thread"], "labelIds": sorted(m["labels"]), "internalDate": str(m["ts"] * 1000),
                "snippet": m["snippet"], "payload": {"headers": [
                    {"name": "From", "value": m["from"]}, {"name": "To", "value": acc},
                    {"name": "Subject", "value": m["subject"]}]}}

    def __call__(self, acc, path, method="GET", body=None, retry=True):
        u = urllib.parse.urlsplit(path)
        q = urllib.parse.parse_qs(u.query)
        if method != "GET":
            self.posts.append((acc, path, body))
        fl = self.filters.setdefault(acc, [])
        if u.path == "/messages" and method == "GET":
            ids = self.search(acc, q.get("q", [""])[0], q.get("labelIds", []), q.get("includeSpamTrash") == ["true"])
            start = int(q.get("pageToken", ["0"])[0])
            per = int(q.get("maxResults", ["100"])[0])
            out = {"messages": [{"id": i, "threadId": self.box[acc][i]["thread"]} for i in ids[start:start + per]]}
            if start + per < len(ids):
                out["nextPageToken"] = str(start + per)
            return out
        if u.path == "/messages/batchModify" and method == "POST":
            for mid in body["ids"]:
                labs = self.box[acc][mid]["labels"]
                labs |= set(body.get("addLabelIds") or [])
                labs -= set(body.get("removeLabelIds") or [])
            return {}
        m = re.fullmatch(r"/threads/([^/]+)/modify", u.path)
        if m and method == "POST":
            for msg in self.box[acc].values():
                if msg["thread"] == m.group(1):
                    msg["labels"] |= set(body.get("addLabelIds") or [])
                    msg["labels"] -= set(body.get("removeLabelIds") or [])
            return {}
        m = re.fullmatch(r"/messages/([^/]+)", u.path)
        if m and method == "GET":
            return self._message(acc, m.group(1))
        m = re.fullmatch(r"/labels/(Label_\d+)", u.path)
        if m:
            return {"id": m.group(1), "messagesTotal": sum(m.group(1) in x["labels"] for x in self.box.get(acc, {}).values())}
        if u.path == "/labels/INBOX":
            return {"threadsUnread": len({x["thread"] for x in self.box.get(acc, {}).values()
                                          if {"INBOX", "UNREAD"} <= x["labels"]})}
        if u.path == "/labels" and method == "GET":
            return {"labels": [{"id": i, "name": n, "type": "user"} for i, n in self._user_labels(acc).items()]}
        if u.path == "/labels" and method == "POST":
            lid = f"Label_{len(self._user_labels(acc)) + 1}"
            self._user_labels(acc)[lid] = body["name"]
            return {"id": lid, "name": body["name"]}
        if u.path == "/profile":
            return {"messagesTotal": len(self.box.get(acc, {}))}
        if u.path == "/settings/filters" and method == "GET":
            return {"filter": [dict(f) for f in fl]}
        if u.path == "/settings/filters" and method == "POST":
            self.n += 1
            f = {"id": f"F{self.n}", **body}
            fl.append(f)
            return dict(f)
        if u.path.startswith("/settings/filters/") and method == "DELETE":
            self.filters[acc] = [f for f in fl if f["id"] != u.path.rsplit("/", 1)[-1]]
            return {}
        raise AssertionError(f"the fake Gmail has no answer for {method} {path}")


class Tables(Db):
    """fakes.Db plus, in memory, the tables these flows read back: unified.msg (the collected history),
    unified.action_log (the Undo journal), unified.settings, unified.ai_plan, unified.ai_sort and unified.ai_sorted."""

    def __init__(self):
        super().__init__()
        self.msg, self.journal, self.settings, self.plans, self.sorts, self.sorted = {}, {}, {}, {}, {}, set()
        self.logs, self.lock, self.qarch = [], threading.RLock(), set()

    def collected(self, acc, mid, sender, subject, inbox=True, age=0):
        self.msg[(acc, mid)] = {"from": sender, "subject": subject, "snippet": subject.lower(), "inbox": inbox,
                                "ts": NOW - age}

    def execute(self, sql, params=None):
        with self.lock:
            got = self._world(" ".join(sql.split()), params or ())
            if got is None:
                return super().execute(sql, params)
            self.sql.append((sql, params))
            return Result(got)

    def _world(self, s, p):  # noqa: C901 - one branch per statement, in the order the flows meet them
        now = datetime.datetime.now(datetime.timezone.utc)
        # unified.msg
        if s.startswith("SELECT id, from_addr FROM unified.msg WHERE account_id = %s AND id = ANY(%s)"):
            return [(i, self.msg[(p[0], i)]["from"]) for i in p[1] if (p[0], i) in self.msg]
        if s.startswith("SELECT id FROM unified.msg WHERE account_id = %s AND id = ANY(%s)"):
            return [(i,) for i in p[1] if (p[0], i) in self.msg]
        if s.startswith("SELECT DISTINCT account_id FROM unified.msg WHERE from_addr = %s"):
            return sorted({(a,) for (a, _), r in self.msg.items() if r["from"] == p[0] and a in p[1]})
        if s.startswith("SELECT DISTINCT ON (account_id) account_id, unsub"):
            return []
        if s.startswith("UPDATE unified.msg SET inbox = false WHERE account_id = %s AND from_addr = %s"):
            for (a, _), r in self.msg.items():
                if a == p[0] and r["from"] == p[1]:
                    r["inbox"] = False
            return []
        if s.startswith("UPDATE unified.msg SET inbox = %s WHERE account_id = %s AND id = ANY(%s)"):
            for i in p[2]:
                if (p[1], i) in self.msg:
                    self.msg[(p[1], i)]["inbox"] = p[0]
            return []
        if s.startswith("INSERT INTO unified.msg"):
            acc, mid, _t, ts, frm, _n, _d, _u, inb, _us, _up, sub, snip = p
            self.msg[(acc, mid)] = {"from": frm, "subject": sub, "snippet": snip, "inbox": inb, "ts": ts}
            return []
        if s.startswith("SELECT subject FROM unified.msg WHERE from_addr = %s"):
            return [(r["subject"],) for (a, _), r in self.msg.items() if r["from"] == p[0] and a in p[1] and r["subject"]]
        if s.startswith("SELECT m.from_addr FROM unified.msg m WHERE m.ts > now() - interval '365 days'"):
            counts = {}
            for (a, _), r in self.msg.items():
                if a in p[0] and r["from"] not in self.plans:
                    counts[r["from"]] = counts.get(r["from"], 0) + 1
            return [(f,) for f, _ in sorted(counts.items(), key=lambda x: -x[1])][:p[1]]
        if s.startswith("SELECT account_id, id, subject, coalesce(snippet, '') FROM unified.msg"):
            return [(a, i, self.msg[(a, i)]["subject"], self.msg[(a, i)]["snippet"])
                    for a in p[0] for i in p[1] if (a, i) in self.msg]
        if s.startswith("SELECT p.addr, p.plan, p.status, p.updated_at"):
            out = []
            for addr, row in self.plans.items():
                mine = [a for (a, _), r in self.msg.items() if r["from"] == addr and a in p[0]]
                out.append((addr, json.loads(row["plan"]), row["status"], row["at"], len(mine), sorted(set(mine))))
            return out
        # unified.action_log, the Undo journal
        if s.startswith("INSERT INTO unified.action_log"):
            i = len(self.journal) + 1
            self.journal[i] = {"account": p[0], "note": p[1], "add": list(p[2]), "remove": list(p[3]), "ids": list(p[4]),
                               "at": now, "started": None, "undone": None}
            return [(i,)]
        if s.startswith("DELETE FROM unified.action_log"):
            return []
        if s.startswith("SELECT id, at, account_id, note, add_labels, remove_labels, cardinality(ids), undone_at"):
            return [(i, r["at"], r["account"], r["note"], r["add"], r["remove"], len(r["ids"]), r["undone"])
                    for i, r in sorted(self.journal.items(), reverse=True) if r["account"] in p[1]]
        if s.startswith("UPDATE unified.action_log SET undo_started_at = now()"):
            r = self.journal.get(p[0])
            if not r or r["undone"] or r["started"] or r["account"] not in p[3]:
                return []
            r["started"] = now
            return [(r["account"], r["add"], r["remove"], r["ids"], r["started"])]
        if s.startswith("SELECT undone_at, undo_started_at FROM unified.action_log"):
            r = self.journal.get(p[0])
            return [(r["undone"], r["started"])] if r else []
        if s.startswith("UPDATE unified.action_log SET undo_started_at = clock_timestamp()"):
            r = self.journal[p[0]]
            if r["started"] != p[1] or r["undone"]:
                return []
            r["started"] = now
            return [(now,)]
        if s.startswith("UPDATE unified.action_log SET undo_started_at = NULL"):
            if self.journal[p[0]]["started"] == p[1]:
                self.journal[p[0]]["started"] = None
            return []
        if s.startswith("UPDATE unified.action_log SET undone_at = now()"):
            if self.journal[p[0]]["started"] == p[1]:
                self.journal[p[0]]["undone"] = now
            return []
        # unified.quarantine_archived: what was already archived when it was quarantined (Release keeps it archived)
        if s.startswith("INSERT INTO unified.quarantine_archived"):
            self.qarch.update((p[0], i) for i in p[1])
            return []
        if s.startswith("DELETE FROM unified.quarantine_archived WHERE account_id = %s"):
            self.qarch -= {(p[0], i) for i in p[1]}
            return []
        if s.startswith("SELECT id FROM unified.quarantine_archived"):
            return [(i,) for i in p[1] if (p[0], i) in self.qarch]
        if "unified.quarantine_archived" in s:   # left_at bookkeeping: kept while an undo can still put mail back
            return []
        # unified.settings (the daily AI call count)
        if s.startswith("INSERT INTO unified.settings (k, v) VALUES (%s, '1')"):
            self.settings[p[0]] = str(int(self.settings.get(p[0], "0")) + 1)
            return [(int(self.settings[p[0]]),)]
        if s.startswith("INSERT INTO unified.settings (k, v) VALUES (%s, %s)"):
            self.settings[p[0]] = p[1]
            return []
        if s.startswith("SELECT v FROM unified.settings WHERE k = %s"):
            return [(self.settings[p[0]],)] if p[0] in self.settings else []
        # unified.ai_plan
        if s.startswith("SELECT status FROM unified.ai_plan WHERE addr = %s"):
            return [(self.plans[p[0]]["status"],)] if p[0] in self.plans else []
        if s.startswith("INSERT INTO unified.ai_plan"):
            self.plans[p[0]] = {"plan": p[1], "status": p[2], "at": now}
            return []
        if s.startswith("UPDATE unified.ai_plan SET status = %s"):
            if p[1] in self.plans:
                self.plans[p[1]].update(status=p[0], at=now)
            return []
        # unified.ai_sort, unified.ai_sorted
        if s.startswith("SELECT addr FROM unified.ai_sort"):
            return [(a,) for a in self.sorts]
        if s.startswith("DELETE FROM unified.ai_sort WHERE addr = %s"):
            self.sorts.pop(p[0], None)
            return []
        if s.startswith("INSERT INTO unified.ai_sort (addr, rule, action)"):
            self.sorts[p[0]] = {"rule": p[1], "action": p[2], "status": "sorting", "done": 0, "total": 0, "kept": 0}
            return []
        if s.startswith("UPDATE unified.ai_sort SET total = %s"):
            self.sorts[p[1]].update(total=p[0], done=0, kept=0, status="sorting")
            return []
        if s.startswith("SELECT rule, action FROM unified.ai_sort WHERE addr = %s"):
            r = self.sorts.get(p[0])
            return [(r["rule"], r["action"])] if r else []
        if s.startswith("UPDATE unified.ai_sort SET done = done + %s"):
            if p[2] in self.sorts:
                self.sorts[p[2]]["done"] += p[0]
                self.sorts[p[2]]["kept"] += p[1]
            return []
        if s.startswith("UPDATE unified.ai_sort SET status = 'active'"):
            if p[0] in self.sorts:
                self.sorts[p[0]]["status"] = "active"
            return []
        if s.startswith("UPDATE unified.ai_sort SET status = %s"):
            if p[1] in self.sorts:
                self.sorts[p[1]]["status"] = p[0]
            return []
        if s.startswith("UPDATE unified.ai_sort SET retries = retries + 1"):
            if p[3] in self.sorts:
                self.sorts[p[3]]["status"] = p[2]
            return []
        if s.startswith("SELECT addr, rule, action, status, done, total, kept FROM unified.ai_sort"):
            return [(a, r["rule"], r["action"], r["status"], r["done"], r["total"], r["kept"]) for a, r in self.sorts.items()]
        if s.startswith("SELECT account_id, id FROM unified.ai_sorted"):
            return [(a, i) for (ad, rk, a, i) in self.sorted if ad == p[0] and rk == p[1] and i in p[2]]
        if s.startswith("INSERT INTO unified.ai_sorted"):
            self.sorted.add(tuple(p))
            return []
        return None


class Provider:
    """The AI provider (urlopen stand-in). A plan request gets an AI-sort plan; a sort request keeps the emails whose
    subject mentions an order. Every request is kept."""
    RULE = "Keep order and shipping emails; the sales and deals are junk."

    def __init__(self):
        self.requests = []

    def __call__(self, req, timeout=None):
        body = json.loads(req.data)
        self.requests.append(body)
        system, user = body["messages"][0]["content"], body["messages"][-1]["content"]
        if system.startswith("You help someone clean up email"):
            ans = {"mode": "ai", "groups": [], "default": "quarantine", "keep_rule": self.RULE,
                   "reason": "Orders matter, sales do not."}
        elif system.startswith("Sort emails from one sender"):
            lines = re.findall(r"^(\d+)\. (.*)$", user, re.M)
            ans = {"keep": [int(n) for n, t in lines if "order" in t.lower()],
                   "drop": [int(n) for n, t in lines if "order" not in t.lower()]}
        else:
            raise AssertionError("unexpected AI request")
        return _Answer(json.dumps({"choices": [{"message": {"content": json.dumps(ans)}}]}).encode())


class _Answer:
    def __init__(self, b):
        self.b = b

    def read(self, *a):
        b, self.b = self.b, b""
        return b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Flow(unittest.TestCase):
    """A running server, signed-in requests, and the faked world behind it."""

    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.quiet = Patched(app.H, log_message=lambda self, *a: None)
        cls.quiet.__enter__()
        cls.srv = app.Server(("127.0.0.1", 0), app.H)
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.quiet.__exit__()

    def token(self, email, exp=None):
        head = _b64(json.dumps({"alg": "RS256", "kid": "k1"}).encode())
        body = _b64(json.dumps({"aud": [AUD], "iss": f"https://{TEAM}", "exp": exp or time.time() + 600,
                                "email": email}).encode())
        sig = self.key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{body}.{_b64(sig)}"

    def setUp(self):
        self.g, self.db, self.acc, self.ai = Mailbox(), Tables(), Accounts(ME, TWO), Provider()
        self.as_me = {"Cf-Access-Jwt-Assertion": self.token(ME)}
        pub = self.key.public_key()
        patches = [
            Patched(access, ENABLED=True, TEAM=TEAM, AUD=AUD, _keys={}, _fetched=0.0, _retry_at=0.0,
                    _fetch_keys=lambda: {"k1": pub}),
            Patched(app, ALLOWED={ME}, HEADER_TRUST=False),
            Patched(core, _labels={}),
            Patched(inbox, _meta={}),
            Patched(ai, KEY="test-key", _sleep=lambda s: None, _running={"busy": False, "done": 0, "total": 0,
                                                                            "error": None},
                    utc_day=lambda: "2026-12-08"),   # one day for the whole flow, even one that runs over midnight UTC
            Patched(ai.urllib.request, urlopen=self.ai),
            Patched(gmailops, gmail_spare=lambda *a, **k: True, _background=lambda fn, *a: fn(*a)),
        ]
        for mod in (core, guard, inbox, collector, gmailops, actions, ai, aisort, analytics):
            names = {k: v for k, v in dict(db=self.db, gmail=self.g, ACC=self.acc,
                                           log=lambda kind, msg, account=None: self.db.logs.append((kind, msg))).items()
                     if k in vars(mod)}
            patches.append(Patched(mod, **names))
        for p in patches:
            p.__enter__()
            self.addCleanup(p.__exit__)
        # the mail: two accounts get the shop's sales and order mail; a friend; and a message whose display name
        # carries the shop's address but which comes from someone else (Gmail's from: search finds it too)
        self.mail(ME, "a00001", f"Deals <{SHOP}>", "SALE ends tonight", age=60)
        self.mail(ME, "a00002", f"Deals <{SHOP}>", "Your order 123 has shipped", age=120)
        self.mail(ME, "a00003", f"Deals <{SHOP}>", "Weekly deals", labels=(), age=86400)
        self.mail(ME, "a00004", f"Pal <{PAL}>", "Lunch on Friday?", labels=("INBOX", "UNREAD"), age=30)
        self.mail(ME, "a00005", f"{SHOP} fan club <{DECOY}>", "Fan mail", age=90)
        self.mail(TWO, "b00001", f"Deals <{SHOP}>", "SALE 50 percent off", age=45)

    def mail(self, who, mid, sender, subject, labels=("INBOX",), age=0):
        acc = "acc1" if who == ME else "acc2"
        self.g.add(acc, mid, sender, subject, labels, age)
        addr = re.search(r"<([^>]+)>", sender).group(1)
        self.db.collected(acc, mid, addr, subject, inbox="INBOX" in labels, age=age)

    def call(self, method, path, body=None, headers=None, signed=True):
        h = dict(self.as_me if signed else {}, **(headers or {}))
        if method == "POST":
            h.setdefault("X-Requested-With", "zero-sum")
            h["Content-Type"] = "application/json"
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        try:
            c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
            r = c.getresponse()
            raw = r.read()
            return r.status, (json.loads(raw) if r.getheader("Content-Type", "").startswith("application/json") else raw)
        finally:
            c.close()

    def ok(self, method, path, body=None):
        code, out = self.call(method, path, body)
        self.assertEqual(code, 200, out)
        return out

    def wait(self, check, what, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            got = check()
            if got:
                return got
            time.sleep(0.02)
        self.fail(f"timed out waiting for {what}")

    def inbox_ids(self):
        return [(it["account"], it["id"]) for it in self.ok("GET", "/api/messages?scope=inbox&limit=30")["items"]]


class SignInInboxRuleUndo(Flow):
    def test_sign_in_read_the_inbox_auto_archive_a_sender_then_undo_it(self):
        # sign-in: no token, a token for someone not allowed, an expired one, a forged plain header: all refused
        self.assertEqual(self.call("GET", "/api/messages", signed=False)[0], 403)
        self.assertEqual(self.call("GET", "/api/messages", headers={"Cf-Access-Jwt-Assertion": self.token(EVE)})[0], 403)
        self.assertEqual(self.call("GET", "/api/messages", headers={
            "Cf-Access-Jwt-Assertion": self.token(ME, exp=time.time() - 3600)})[0], 403)
        self.assertEqual(self.call("GET", "/api/messages", signed=False,
                                   headers={"Cf-Access-Authenticated-User-Email": ME})[0], 403)
        code, page = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"<html", page.lower())

        # the inbox: both accounts, newest first, unread counted per account
        accounts = {a["email"]: a for a in self.ok("GET", "/api/accounts")}
        self.assertEqual((accounts[ME]["unread"], accounts[TWO]["unread"]), (1, 0))
        items = self.ok("GET", "/api/messages?scope=inbox&limit=30")["items"]
        self.assertEqual([it["id"] for it in items], ["a00004", "b00001", "a00001", "a00005", "a00002"])
        self.assertEqual(items[1]["email"], TWO)
        self.assertEqual(items[0]["fromAddr"], PAL)

        # the rule: Auto-archive the shop in every account that gets its mail (a filter, and the mail there now)
        out = self.ok("POST", "/api/sender", {"addr": SHOP, "action": "autoarchive"})
        self.assertEqual([r["ok"] for r in out["results"]], [True, True], out)
        self.assertFalse(out["partial"])
        self.assertEqual(self.inbox_ids(), [("acc1", "a00004"), ("acc1", "a00005")])   # the decoy is not the shop's
        for acc in ("acc1", "acc2"):
            self.assertEqual([(f["criteria"], f["action"]) for f in self.g.filters[acc]],
                             [({"from": SHOP}, {"removeLabelIds": ["INBOX"]})])
        self.assertEqual(self.g.where("acc1", "a00003"), set())          # already archived: untouched
        self.assertFalse(self.db.msg[("acc1", "a00001")]["inbox"])

        # Undo: the list shows one entry per account, newest first; each puts that account's mail back
        undo = self.ok("GET", "/api/undo")["actions"]
        self.assertEqual([(u["email"], u["count"], u["undone"]) for u in undo], [(TWO, 1, None), (ME, 2, None)])
        self.assertTrue(all(u["note"] == f"autoarchive {SHOP}" for u in undo), undo)
        for u in undo:
            self.assertEqual(self.ok("POST", "/api/undo", {"id": u["id"]})["restored"], u["count"])
        self.assertEqual(self.inbox_ids(), [("acc1", "a00004"), ("acc2", "b00001"), ("acc1", "a00001"),
                                            ("acc1", "a00005"), ("acc1", "a00002")])
        self.assertEqual(self.g.where("acc1", "a00003"), set())          # Undo does not pull old archive in
        self.assertTrue(self.db.msg[("acc1", "a00001")]["inbox"])        # the local history says so too
        self.assertTrue(all(u["undone"] for u in self.ok("GET", "/api/undo")["actions"]))
        code, again = self.call("POST", "/api/undo", {"id": undo[0]["id"]})   # a second click changes nothing
        self.assertEqual((code, again), (400, {"error": "already undone"}))
        # the filter stays (Keep or Reset removes it): Undo puts the mail back, it does not change the rule
        self.assertEqual(len(self.g.filters["acc1"]), 1)

    def test_every_change_needs_the_signed_in_user_and_the_page_header(self):
        for headers, signed in (({}, False), ({"X-Requested-With": ""}, True),
                                ({"Cf-Access-Jwt-Assertion": self.token(EVE)}, True)):
            code, _ = self.call("POST", "/api/sender", {"addr": SHOP, "action": "autoarchive"}, headers, signed)
            self.assertIn(code, (400, 403))
        self.assertEqual(self.g.posts, [])
        self.assertEqual(self.db.journal, {})


class AiSortPlanApplyUndo(Flow):
    def test_analyze_plan_apply_as_ai_sort_then_undo_what_it_moved(self):
        self.assertTrue(self.ok("GET", "/api/config")["ai"])
        # analyze: the biggest sender is planned in the background; the page polls the plans
        started = self.ok("POST", "/api/ai/analyze", {"limit": 1})
        self.assertEqual(started, {"started": True, "senders": 1})
        plans = self.wait(lambda: (lambda p: p if not p["running"]["busy"] else None)(self.ok("GET", "/api/ai/plans")),
                          "the analysis")
        self.assertIsNone(plans["running"]["error"])
        plan = plans["plans"][0]
        self.assertEqual((plan["addr"], plan["status"], plan["mode"], plan["default"]), (SHOP, "new", "ai", "quarantine"))
        self.assertEqual(plan["keep_rule"], Provider.RULE)
        self.assertEqual(sorted(a["email"] for a in plan["accounts"]), [ME, TWO])
        sent = self.ai.requests[0]["messages"]
        self.assertNotIn("SALE", sent[0]["content"])                    # subjects travel as data, not instructions
        self.assertIn("SALE ends tonight", sent[1]["content"])

        # the preview of the rule on recent mail, then apply it as an AI sort
        verdicts = self.ok("POST", "/api/ai/classify", {"addr": SHOP, "rule": plan["keep_rule"]})["verdicts"]
        self.assertEqual(verdicts, {"a00001": False, "a00002": True, "a00003": False, "b00001": False})
        self.assertNotIn("Fan mail", json.dumps(self.ai.requests))   # someone else's mail never went to the AI
        before = {(a, i): self.g.where(a, i) for a in self.g.box for i in self.g.box[a]}
        out = self.ok("POST", "/api/ai/apply", {"addr": SHOP, "mode": "ai", "rule": plan["keep_rule"],
                                                 "default": plan["default"]})
        self.assertTrue(out["results"][0]["ok"], out)
        sort = self.wait(lambda: (lambda s: s.get(SHOP) if s.get(SHOP, {}).get("status") != "sorting" else None)(
            self.ok("GET", "/api/ai/sorting")), "the AI sort")
        # the pass goes over all 5 the search found (the decoy included: looked at, then left alone), keeps 1
        self.assertEqual((sort["status"], sort["total"], sort["done"], sort["kept"]), ("active", 5, 5, 1), sort)
        q1, q2 = (next(i for i, n in self.g.labels[a].items() if n == "Quarantine") for a in ("acc1", "acc2"))
        self.assertEqual(self.g.where("acc1", "a00001"), {q1})              # sale: out of the inbox, held
        self.assertEqual(self.g.where("acc2", "b00001"), {q2})
        self.assertEqual(self.g.where("acc1", "a00003"), {q1})              # archived sale: held, still not in the inbox
        self.assertEqual(self.g.where("acc1", "a00002"), {"INBOX"})         # the order: kept where it was
        self.assertEqual(self.g.where("acc1", "a00005"), {"INBOX"})         # someone else's mail: never judged
        self.assertEqual(self.db.plans[SHOP]["status"], "applied")
        self.assertEqual(self.inbox_ids(), [("acc1", "a00004"), ("acc1", "a00005"), ("acc1", "a00002")])

        # Undo every entry the sort wrote: the mail is back exactly where it was before the sort
        undo = self.ok("GET", "/api/undo")["actions"]
        self.assertEqual(sorted((u["email"], u["note"], u["count"]) for u in undo),
                         [(ME, f"AI sort {SHOP} (already archived)", 1), (ME, f"AI sort {SHOP} (in the inbox)", 1),
                          (TWO, f"AI sort {SHOP} (in the inbox)", 1)])
        for u in undo:
            self.assertEqual(self.ok("POST", "/api/undo", {"id": u["id"]})["restored"], 1)
        self.assertEqual({(a, i): self.g.where(a, i) for a in self.g.box for i in self.g.box[a]}, before)
        # and Stop AI sort, so the next collector run does not sort that mail again
        self.ok("POST", "/api/ai/stop-sort", {"addr": SHOP})
        self.assertEqual(self.ok("GET", "/api/ai/sorting"), {})

        # every AI call was counted against today's cap: one plan, one preview, one sort batch
        self.assertEqual(len(self.ai.requests), 3)
        self.assertEqual([v for k, v in self.db.settings.items() if k.startswith("ai_calls:")], ["3"])
        self.assertEqual(self.db.settings["ai_calls:2026-12-08"], "3")


class InboxTabActions(Flow):
    def test_read_a_message_delete_it_and_undo_from_the_toast_then_archive_a_thread(self):
        msg = self.ok("GET", "/api/message?account=acc1&id=a00004")
        self.assertEqual((msg["subject"], msg["email"]), ("Lunch on Friday?", ME))
        self.ok("POST", "/api/action", {"account": "acc1", "threadId": "fa00004", "action": "read"})
        self.assertEqual(self.g.where("acc1", "a00004"), {"INBOX"})
        self.assertEqual(self.ok("GET", "/api/accounts")[0]["unread"], 0)

        # Delete: only that message, to Trash, with the journal entry the toast's Undo names
        out = self.ok("POST", "/api/action", {"account": "acc1", "threadId": "fa00001", "id": "a00001", "action": "delete"})
        self.assertEqual(out["count"], 1)
        self.assertEqual(self.g.where("acc1", "a00001"), {"INBOX", "TRASH"})
        self.assertNotIn(("acc1", "a00001"), self.inbox_ids())
        self.assertEqual(self.ok("POST", "/api/undo", {"id": out["undo"]})["restored"], 1)
        self.assertEqual(self.g.where("acc1", "a00001"), {"INBOX"})
        self.assertIn(("acc1", "a00001"), self.inbox_ids())

        # a protected sender's mail is refused before Gmail changes anything
        self.ok("POST", "/api/sender", {"addr": PAL, "action": "protect"})
        code, err = self.call("POST", "/api/action", {"account": "acc1", "threadId": "fa00004", "id": "a00004",
                                                     "action": "delete"})
        self.assertEqual(code, 409, err)
        self.assertEqual(self.g.where("acc1", "a00004"), {"INBOX"})

        # Archive works on the thread
        self.ok("POST", "/api/action", {"account": "acc2", "threadId": "fb00001", "action": "archive"})
        self.assertEqual(self.g.where("acc2", "b00001"), set())
        self.assertNotIn(("acc2", "b00001"), self.inbox_ids())


class WordPlanApplyUndo(Flow):
    def test_a_word_plan_keeps_and_stars_orders_quarantines_the_rest_and_undo_puts_it_back(self):
        before = {(a, i): self.g.where(a, i) for a in self.g.box for i in self.g.box[a]}
        plan = {"addr": SHOP, "groups": [{"label": "Orders", "words": ["order"], "action": "keep"}],
                "default": "quarantine"}
        steps = self.ok("POST", "/api/sender/preview", plan)["steps"]
        self.assertEqual([(s["what"], s["total"]) for s in steps], [("Orders", 1), ("everything else", 3)])
        out = self.ok("POST", "/api/ai/apply", plan)
        self.assertEqual([r["ok"] for r in out["results"]], [True, True], out)
        q1 = next(i for i, n in self.g.labels["acc1"].items() if n == "Quarantine")
        self.assertEqual(self.g.where("acc1", "a00002"), {"INBOX", "STARRED"})
        self.assertEqual(self.g.where("acc1", "a00001"), {q1})
        self.assertEqual(self.g.where("acc1", "a00003"), {q1})
        self.assertEqual(self.g.where("acc1", "a00005"), {"INBOX"})   # not the shop's mail
        self.assertEqual(len(self.g.filters["acc1"]), 2)                # keep & star, and quarantine the rest
        for u in self.ok("GET", "/api/undo")["actions"]:
            self.ok("POST", "/api/undo", {"id": u["id"]})
        self.assertEqual({(a, i): self.g.where(a, i) for a in self.g.box for i in self.g.box[a]}, before)


class QuarantineTab(Flow):
    def test_quarantine_a_sender_release_it_then_quarantine_again_delete_all_and_undo(self):
        out = self.ok("POST", "/api/sender", {"addr": SHOP, "action": "quarantine"})
        self.assertEqual([r["ok"] for r in out["results"]], [True, True], out)
        self.assertEqual(self.ok("GET", "/api/quarantine/count"), {"total": 4})
        tab = self.ok("GET", "/api/quarantine")
        self.assertEqual([(g["addr"], g["count"]) for g in tab["senders"]], [(SHOP, 4)])   # not the decoy
        self.assertEqual(self.inbox_ids(), [("acc1", "a00004"), ("acc1", "a00005")])

        # Release the sender: what came from the inbox goes back there, what was archived stays archived, and the
        # quarantine filter goes, so new mail reaches the inbox again
        out = self.ok("POST", "/api/quarantine", {"action": "release", "sender": SHOP})
        self.assertTrue(all(r["ok"] for r in out["results"]), out)
        self.assertEqual(self.g.where("acc1", "a00001"), {"INBOX"})
        self.assertEqual(self.g.where("acc1", "a00003"), set())
        self.assertEqual(self.g.where("acc2", "b00001"), {"INBOX"})
        self.assertEqual(self.g.filters["acc1"], [])
        self.assertEqual(self.ok("GET", "/api/quarantine/count"), {"total": 0})

        # Quarantine again, then Delete all: to Trash, and the Undo puts it back in Quarantine
        self.ok("POST", "/api/sender", {"addr": SHOP, "action": "quarantine"})
        q1 = next(i for i, n in self.g.labels["acc1"].items() if n == "Quarantine")
        out = self.ok("POST", "/api/quarantine", {"action": "delete", "all": True})
        self.assertTrue(all(r["ok"] for r in out["results"]), out)
        self.assertEqual(self.g.where("acc1", "a00001"), {"TRASH"})
        undo = [u for u in self.ok("GET", "/api/undo")["actions"] if u["note"].startswith("quarantine delete")]
        self.assertEqual(sorted((u["email"], u["count"]) for u in undo), [(ME, 3), (TWO, 1)])
        for u in undo:
            self.ok("POST", "/api/undo", {"id": u["id"]})
        self.assertEqual(self.g.where("acc1", "a00001"), {q1})
        self.assertEqual(self.g.where("acc1", "a00003"), {q1})
        self.assertEqual(self.ok("GET", "/api/quarantine/count"), {"total": 4})


if __name__ == "__main__":
    unittest.main()
