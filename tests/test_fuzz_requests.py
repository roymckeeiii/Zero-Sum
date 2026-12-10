"""Fuzzing the request bodies: every POST handler in app.POST gets bodies made from a valid one with fields swapped for
wrong types, huge and odd numbers (NaN, infinity, 2**70), unicode, nesting and missing keys. A handler may refuse
(ValueError or KeyError, answered 400; PermissionError, 409) but nothing else: any other exception is the 502
"Something went wrong" page, which says the server broke, not that the request was wrong. A refused request must not
have changed anything in Gmail first.

Seeded (stdlib random), with a fixed number of bodies per handler, so every run is the same."""
import copy, os, random, sys, threading, types, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import actions, ai, aisort, analytics, app, collector, core, gmailops, guard, inbox, rulesync  # noqa: E402
from fakes import Accounts, Db, Gmail, Patched  # noqa: E402

SEED, ROUNDS = 1405, 250
REFUSALS = (ValueError, KeyError, PermissionError)
ATOMS = [None, True, False, 0, -1, 1, 2 ** 70, -(2 ** 70), 1.5, float("nan"), float("inf"), "", " ", "a", "acc1", "acc9",
         "deals@shop.com", "@shop.com", "x" * 3000, "\u202e\x00\ud7ff\U0001F600", "1", "-5", "keep", "delete", "archive",
         "quarantine", "release", "ai", "words", "block", "spam", "protect", "unprotect", "trash", "star", "ab12cd34",
         "\U0001F4E6", "()", "-", "OR"]
KEYS = ["action", "addr", "id", "threadId", "account", "accounts", "keep", "items", "sender", "all", "text", "groups",
        "default", "mode", "rule", "words", "on", "apply", "confirm", "include", "outbound", "destinations", "limit",
        "undo", "label"]
# a body each handler accepts, mutated below
VALID = {
    "/api/action": {"action": "archive", "account": "acc1", "id": "ab12cd34", "threadId": "ab12cd34"},
    "/api/sender": {"addr": "deals@shop.com", "action": "archive", "keep": ["order"], "accounts": ["acc1"]},
    "/api/sender/preview": {"addr": "deals@shop.com", "action": "delete", "keep": ["order"], "accounts": ["acc1", "acc2"]},
    "/api/quarantine": {"action": "release", "sender": "deals@shop.com", "items": [{"account": "acc1", "id": "ab12cd34"}],
                        "all": False},
    "/api/undo": {"id": 1},
    "/api/protect/bulk": {"text": "a@b.com, c.com"},
    "/api/filters/adopt": {"apply": False},
    "/api/ai/suggest": {"addr": "deals@shop.com"},
    "/api/ai/analyze": {"limit": 5},
    "/api/ai/apply": {"addr": "deals@shop.com", "groups": [{"label": "Orders", "words": ["order"], "action": "keep"}],
                      "default": "quarantine", "mode": "words", "rule": "keep orders", "accounts": ["acc1"]},
    "/api/ai/skip": {"addr": "deals@shop.com", "undo": True},
    "/api/ai/classify": {"addr": "deals@shop.com", "rule": "keep orders"},
    "/api/ai/stop-sort": {"addr": "deals@shop.com"},
    "/api/ai/background": {"on": True},
    "/api/rules/sync": {"confirm": ["k"]},
    "/api/rules/restore": {"id": 1},
    "/api/rules/include": {"rule": "r1", "account": "acc2", "include": True, "outbound": True, "destinations": "x"},
    "/api/rules/auto": {"on": True},
}
SKIP = {"/api/collect"}   # starts the collector thread and reads nothing from the body


class NoThread:
    """threading.Thread for the handlers: background work is not started (it would outlive the fakes)."""

    def __init__(self, *a, **k):
        pass

    def start(self):
        pass


class Fuzz:
    def __init__(self, seed):
        self.r = random.Random(seed)

    def value(self, depth=0):
        x = self.r.random()
        if depth < 3 and x < 0.15:
            return [self.value(depth + 1) for _ in range(self.r.randint(0, 3))]
        if depth < 3 and x < 0.3:
            return {self.r.choice(KEYS): self.value(depth + 1) for _ in range(self.r.randint(0, 3))}
        return self.r.choice(ATOMS)

    def mutate(self, x, depth=0):
        if isinstance(x, dict) and x and self.r.random() < 0.7:
            k = self.r.choice(sorted(x))
            y = self.r.random()
            if y < 0.15:
                del x[k]
            elif y < 0.6:
                x[k] = self.value()
            else:
                x[k] = self.mutate(x[k], depth + 1)
            return x
        if isinstance(x, list) and x and self.r.random() < 0.7:
            i = self.r.randrange(len(x))
            x[i] = self.mutate(x[i], depth + 1) if self.r.random() < 0.5 else self.value()
            return x
        return self.value()

    def body(self, path):
        if path in VALID and self.r.random() < 0.85:
            b = copy.deepcopy(VALID[path])
            for _ in range(self.r.randint(1, 3)):
                b = self.mutate(b)
            if isinstance(b, dict):
                return b
        return {self.r.choice(KEYS): self.value() for _ in range(self.r.randint(0, 5))}


class Bodies(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.db, self.gmail = Db(), Gmail()
        self.db.on("ai_calls", [(1,)])
        self.gmail.meta["ab12cd34"] = "Deals <deals@shop.com>"
        accs = Accounts("me@x.com", "two@x.com")
        threads = types.SimpleNamespace(**{k: getattr(threading, k) for k in dir(threading) if not k.startswith("__")})
        threads.Thread = NoThread
        answer = '{"action": "archive", "keep_words": ["order"], "keep": [1], "drop": []}'
        patches = [Patched(ai, KEY="k", _post=lambda payload, timeout: {"choices": [{"message": {"content": answer}}]})]
        for m in (core, guard, inbox, actions, gmailops, aisort, ai, analytics, collector, rulesync):
            names = {n: v for n, v in (("db", self.db), ("gmail", self.gmail), ("ACC", accs)) if hasattr(m, n)}
            if hasattr(m, "threading"):
                names["threading"] = threads
            patches.append(Patched(m, **names))
        for p in patches:
            p.__enter__()
            self.addCleanup(p.__exit__)

    def test_every_handler_refuses_a_bad_body_with_400_or_409_and_changes_nothing_first(self):
        fuzz, broken = Fuzz(SEED), {}
        for path in sorted(set(app.POST) - SKIP):
            for _ in range(ROUNDS):
                ai._running.update(busy=False)   # an analysis "started" by an earlier body never ends (no threads)
                d = fuzz.body(path)
                before = len(self.gmail.calls)
                try:
                    app.POST[path](d)
                except REFUSALS:
                    if len(self.gmail.calls) != before:
                        broken.setdefault((path, "changed Gmail, then refused"), repr(d)[:300])
                except Exception as e:  # noqa: BLE001 - what this test looks for
                    broken.setdefault((path, type(e).__name__), f"{repr(d)[:300]} -> {e!r}"[:400])
        self.assertEqual(broken, {})

    def test_a_keep_word_that_cleans_to_nothing_is_refused_not_dropped(self):
        # dropped, the mail it was meant to keep would get the destructive action with the rest
        for words in (["\U0001F4E6"], ["order", "()"], ["-"]):
            with self.subTest(words=words), self.assertRaises(ValueError):
                guard.keep_query(words)
        self.assertIsNone(guard.keep_query(["", "   "]))   # blank words are no words, as before

    def test_keep_words_must_be_a_list_of_text(self):
        # a string would be read letter by letter ("order" -> o, r, d, e, r): the word itself would be lost
        for words in ("order", {"order": 1}, 5, float("inf"), [["order"]], [{"w": "order"}], [True]):
            with self.subTest(words=words), self.assertRaises(ValueError):
                guard.keep_query(words)
        self.assertEqual(guard.keep_query(("order", 2024)), "subject:(order OR 2024)")

    def test_a_sender_action_with_keep_as_text_is_refused_before_any_change(self):
        with self.assertRaises(ValueError):
            actions.sender_action({"addr": "deals@shop.com", "action": "delete", "keep": "order"})
        self.assertEqual(self.gmail.calls, [])


if __name__ == "__main__":
    unittest.main()
