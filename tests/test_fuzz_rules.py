"""Fuzzing rule definitions: the master account's Inbox Zero rules and actions as rule sync reads them (any value its
columns can hold: NULL, empty, unicode, NUL, huge text, an action type a later Inbox Zero adds, a LABEL action with
no label), and the stored state it reads back (rule_map hashes, the automatic-delete count). Through the Rules tab
(state), the preview and a confirmed sync, with the fake database (tests/test_rulesync.py's World):

- nothing raises but the documented refusals (PermissionError, ValueError);
- an action that is not known to stay inside the account is never copied without an OK for it, whatever its type.

Seeded (stdlib random), with a fixed number of rule sets, so every run is the same."""
import os, random, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import rulesync  # noqa: E402
from fakes import Patched  # noqa: E402
from test_rulesync import World, action, rule  # noqa: E402

SEED, ROUNDS = 1408, 120
TEXT = [None, "", " ", "Receipts", "a/b", "\u202e", "\x00", "x" * 5000, "\U0001F4E6", "x@y.com", "https://h.example/x",
        "AND", "OR"]
TYPES = sorted(rulesync.LOCAL_ACTION_TYPES | rulesync.OUTBOUND_ACTION_TYPES | rulesync.SKIP_ACTION_TYPES) + [
    "NEW_TYPE", "", "label"]


class Rules(World):
    maxDiff = None

    def setUp(self):
        super().setUp()
        p = Patched(rulesync, setting=lambda k, default=None: self.settings.get(k, default))
        p.__enter__()
        self.addCleanup(p.__exit__)

    def scramble(self, r):
        self.rules["acc1"], self.actions = [], {}
        for i in range(r.randint(0, 4)):
            rid = f"m{i}"
            over = {f: r.choice(TEXT) for f in rulesync.RULE_FIELDS if r.random() < 0.5}
            over.update({k: r.choice([True, False, None]) for k in ("enabled", "automate", "runOnThreads")
                         if r.random() < 0.3})
            if over.get("name") is None:
                over["name"] = r.choice(TEXT[1:])
            self.rules["acc1"].append(rule(rid, **over))
            acts = []
            for _ in range(r.randint(0, 3)):
                a = action(rid, r.choice(TYPES), r.choice(TEXT), r.choice([None, "L_master", "L_gone"]))
                fields = list(a)
                for k in range(1, len(fields) - 1):
                    f = rulesync.ACTION_FIELDS[k - 1]   # each column holds what its type can: text, or a number
                    if f != "type" and r.random() < 0.3:
                        fields[k] = r.choice([None, 0, -1, 2 ** 40] if f == "delayInMinutes" else TEXT)
                acts.append(tuple(fields))
            self.actions[rid] = acts
        self.include = {(f"m{i}", a) for i in range(4) for a in ("acc2", "acc3") if r.random() < 0.5}
        self.map = [(f"m{i}", "acc2", f"t{i}", r.choice(["", "x", None, "0" * 20])) for i in range(4) if r.random() < 0.3]
        self.settings = {k: r.choice(["", "0", "2", "x", "-1", "99999999999999999999"])
                         for k in (rulesync.AUTO_USED_KEY,) if r.random() < 0.5}

    def test_any_rule_set_is_shown_previewed_and_synced_without_a_crash_or_an_unasked_send(self):
        r, broken, self.copies = random.Random(SEED), {}, 0
        for n in range(ROUNDS):
            self.scramble(r)
            self.db.sql.clear()
            for name, call in (("state", rulesync.state), ("preview", lambda: rulesync.sync(apply=False)),
                               ("sync", lambda: rulesync.sync(apply=True, confirm=["master-change"])),
                               ("auto", lambda: rulesync.sync(apply=True, auto=True))):
                try:
                    call()
                except (PermissionError, ValueError):
                    pass
                except Exception as e:  # noqa: BLE001 - what this test looks for
                    broken.setdefault((name, type(e).__name__, str(e)[:60]), n)
            self.copies += len(self.db.said('INSERT INTO "Action"'))
            for _, p in self.db.said('INSERT INTO "Action"'):
                kind = p[-len(rulesync.ACTION_FIELDS)]   # the values end with the ACTION_FIELDS, "type" first
                if kind not in rulesync.LOCAL_ACTION_TYPES:
                    broken.setdefault(("copied a sending action", kind), n)
        self.assertEqual(broken, {})
        self.assertGreater(self.copies, 0)   # the check above saw real copies being made

    def test_a_bad_automatic_delete_count_counts_as_used_up(self):
        # unified.settings holds our own count. Not a number: every automatic run failed. Negative: the automatic
        # sync could delete more copies than AUTO_MAX_DELETES. Either way it now deletes nothing until Sync now.
        self.db.on("INSERT INTO unified.settings", lambda p: self.settings.update({p[0]: p[1]}) or [])
        self.rules["acc1"] = [rule("keep", "Kept")]
        n = rulesync.AUTO_MAX_DELETES + 2
        self.rules["acc2"] = [rule(f"t{i}", f"R{i}") for i in range(n)]
        for count in ("x", " ", "-2", "-99"):
            with self.subTest(count=count):
                self.map = [(f"m{i}", "acc2", f"t{i}", "h") for i in range(n)] + [("keep", "acc2", "tk", "h")]
                self.settings[rulesync.AUTO_USED_KEY] = count
                self.db.sql.clear()
                res = rulesync.sync(apply=True, auto=True)
                self.assertEqual(self.db.said('DELETE FROM "Rule"'), [])
                self.assertEqual([o["op"] for o in res["ops"]].count("held"), n)
        self.settings[rulesync.AUTO_USED_KEY] = "0"   # a good count still deletes, within the cap
        self.map = [("m0", "acc2", "t0", "h"), ("keep", "acc2", "tk", "h")]
        self.db.sql.clear()
        rulesync.sync(apply=True, auto=True)
        self.assertEqual(len(self.db.said('DELETE FROM "Rule"')), 1)


if __name__ == "__main__":
    unittest.main()
