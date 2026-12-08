"""Fuzzing the parts of a Gmail message that strangers write: the From, To, Subject and List-Unsubscribe headers,
the preview and the body. Gmail hands them back decoded, so they can hold anything an encoded word can carry: NUL,
lone surrogates, control and bidi characters, huge values. With the fake Gmail and database (nothing leaves the
machine):

- the collector (_store) stores every such message, and every text it passes to Postgres is text Postgres accepts.
  A NUL (Postgres text cannot hold one) or a lone surrogate (not encodable as UTF-8) failed the whole batch's
  INSERT; the collector then stopped at that batch on every run, so one hostile email wedged collection for good;
- inbox.meta, recipients, parse_unsub and body_of never raise on them; body_of reads a part it cannot decode as
  empty, and a deeply nested message does not blow the stack.

Seeded (stdlib random), with a fixed number of messages, so every run is the same."""
import base64, os, random, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import collector, core, inbox  # noqa: E402
from fakes import Db, Patched  # noqa: E402

SEED, ROUNDS = 1407, 300
PIECES = ["", " ", "a@x.com", "A <a@x.com>", '"Q, R" <q@r.org>', "<https://u.example/x>", "<mailto:u@x.com>", "<", ">",
          ",", ";", "@", '"', "\x00", "\ud800", "\udfff", "\u202e", "\x1b[2J", "\r\n", "\t", "\U0001F4E6", "=?utf-8?b?AA==?=",
          "x" * 5000, "List-Unsubscribe=One-Click", "One-Click", "(comment)", "\\", "\ufeff"]


def text(r):
    return "".join(r.choice(PIECES) for _ in range(r.randint(0, 6)))


def safe_for_postgres(v):
    if not isinstance(v, str):
        return True
    if "\x00" in v:
        return False
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class Messages(unittest.TestCase):
    def message(self, r, mid):
        hs = [{"name": r.choice(["From", "from", "To", "Subject", "List-Unsubscribe", "List-Unsubscribe-Post", "X"]),
               "value": text(r)} for _ in range(r.randint(0, 6))]
        return {"id": mid, "threadId": "t" + mid, "internalDate": str(r.randint(0, 2 ** 42)),
                "labelIds": r.sample(["INBOX", "UNREAD", "TRASH", "SPAM", "STARRED", "Label_1"], r.randint(0, 3)),
                "snippet": text(r), "payload": {"headers": hs}}

    def test_the_collector_stores_any_message_as_text_postgres_accepts(self):
        r, msgs = random.Random(SEED), {}
        for i in range(ROUNDS):
            msgs[f"m{i}"] = self.message(r, f"m{i}")
        db = Db()

        def gmail(acc, path, method="GET", body=None, retry=True):
            return msgs[path.split("/messages/")[1].split("?")[0]]
        with Patched(collector, db=db, gmail=gmail):
            self.assertEqual(collector._store("acc1", list(msgs)), ROUNDS)
        rows = [p for s, p in db.said("INSERT INTO unified.msg")]
        self.assertEqual(len(rows), ROUNDS)
        bad = [(row[1], i, v) for row in rows for i, v in enumerate(row) if not safe_for_postgres(v)]
        self.assertEqual(bad[:5], [])

    def test_a_nul_in_the_subject_is_dropped_not_stored(self):
        msg = {"id": "m1", "threadId": "t", "internalDate": "1000", "labelIds": [], "snippet": "pre\x00view",
               "payload": {"headers": [{"name": "From", "value": "Ev\x00e <eve@x.com>"},
                                       {"name": "Subject", "value": "hi\x00 there\ud800"}]}}
        db = Db()
        with Patched(collector, db=db, gmail=lambda *a, **k: msg):
            collector._store("acc1", ["m1"])
        row = db.said("INSERT INTO unified.msg")[0][1]
        self.assertEqual((row[11], row[12]), ("hi there\ufffd", "preview"))

    def test_meta_recipients_and_unsubscribe_never_raise(self):
        r = random.Random(SEED + 1)
        acc = {"id": "acc1", "email": "me@x.com"}
        for i in range(ROUNDS):
            msg = self.message(r, f"n{i}")
            with Patched(inbox, gmail=lambda *a, msg=msg, **k: msg, labels=lambda a: {"Label_1": "Work"}):
                item = inbox.meta(acc, f"n{i}")
            self.assertIsInstance(item["subject"], str)
            self.assertIsInstance(inbox.recipients(text(r)), str)
            u = collector.parse_unsub(text(r))
            self.assertTrue(u is None or u.lower().startswith(("https://", "mailto:")), u)
        inbox._meta.clear()

    def part(self, r, depth=0):
        x = r.random()
        if depth < 4 and x < 0.3:
            return {"mimeType": r.choice(["multipart/alternative", "multipart/mixed"]),
                    "parts": [self.part(r, depth + 1) for _ in range(r.randint(0, 3))]}
        raw = text(r).encode("utf-8", "surrogatepass")
        data = r.choice([base64.urlsafe_b64encode(raw).decode().rstrip("="), "a", "a===", "!!!!", "", "QUJD\x00"])
        return {"mimeType": r.choice(["text/plain", "text/html", "image/png"]), "body": {"data": data}}

    def test_body_of_reads_any_part_tree(self):
        r = random.Random(SEED + 2)
        for _ in range(ROUNDS):
            kind, body = inbox.body_of(self.part(r))
            self.assertIn(kind, ("html", "text"))
            self.assertIsInstance(body, str)

    def test_a_part_that_is_not_base64_reads_as_empty(self):
        self.assertEqual(inbox.body_of({"mimeType": "text/plain", "body": {"data": "a"}}), ("text", ""))

    def test_a_deeply_nested_message_does_not_blow_the_stack(self):
        p = {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(b"deep").decode()}}
        for _ in range(5000):
            p = {"mimeType": "multipart/mixed", "parts": [p]}
        self.assertEqual(inbox.body_of(p), ("text", "deep"))

    def test_pg_text(self):
        self.assertEqual(core.pg_text("a\x00b\ud800c"), "ab\ufffdc")
        self.assertEqual(core.pg_text(None), "")
        self.assertEqual(core.pg_text("abcdef", 3), "abc")


if __name__ == "__main__":
    unittest.main()
