"""The collector's run over every account and the AI sort endpoints the page calls (start, status, stop, preview)."""
import os, sys, types, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import aisort, collector  # noqa: E402
from fakes import Accounts, Db, Patched  # noqa: E402


class CollectAll(unittest.TestCase):
    def setUp(self):
        self.db, self.logged, self.stored, self.done = Db(), [], {}, []
        p = Patched(collector, db=self.db, ACC=Accounts("me@x.com", "two@x.com", "three@x.com"),
                    log=lambda kind, msg, acc=None: self.logged.append((kind, acc)),
                    setting=lambda k, d=None: self.stored.get(k, d),
                    set_setting=lambda k, v: self.stored.__setitem__(k, str(v)))
        p.__enter__()
        self.addCleanup(p.__exit__)

    def collect(self, outcome):
        def collect_account(acc):
            self.done.append(acc["id"])
            r = outcome.get(acc["id"], 0)
            if isinstance(r, Exception):
                raise r
            return r
        with Patched(collector, collect_account=collect_account):
            collector.collect_all()

    def test_one_failing_account_is_recorded_and_the_others_are_still_collected(self):
        self.collect({"acc1": RuntimeError("Gmail GET /messages: 500 busy"), "acc2": 3})
        self.assertEqual(self.done, ["acc1", "acc2", "acc3"])
        self.assertEqual(self.logged, [("collect-error", "me@x.com")])
        (_sql, params), = self.db.said("INSERT INTO unified.collect_state (account_id, error)")
        self.assertEqual(params[0], "acc1")
        self.assertIn("500 busy", params[1])

    def test_a_database_that_fails_while_recording_one_error_does_not_stop_the_other_accounts(self):
        def down(params):
            raise OSError("database connection lost")
        self.db.on("INSERT INTO unified.collect_state (account_id, error)", down)
        self.collect({"acc1": RuntimeError("Gmail GET /messages: 500 busy"), "acc2": 3})
        self.assertEqual(self.done, ["acc1", "acc2", "acc3"])
        self.assertEqual(self.logged, [("collect-error", "me@x.com")])

    def test_a_busy_shared_quota_is_left_for_the_next_run_without_an_error(self):
        self.collect({"acc2": RuntimeError("Gmail GET /messages: 403 Quota exceeded for quota metric")})
        self.assertEqual(self.done, ["acc1", "acc2", "acc3"])
        self.assertEqual((self.logged, self.db.said("INSERT INTO unified.collect_state")), ([], []))

    def test_a_run_already_going_is_not_doubled(self):
        collector.COLLECT_LOCK.acquire()
        try:
            self.collect({})
        finally:
            collector.COLLECT_LOCK.release()
        self.assertEqual(self.done, [])
        self.collect({})   # and the lock was not left taken by the skipped run
        self.assertEqual(len(self.done), 3)

    def test_the_lock_is_released_when_the_run_fails_before_any_account(self):
        with Patched(collector, ACC=types.SimpleNamespace(list=lambda: (_ for _ in ()).throw(RuntimeError("db down")))):
            with self.assertRaises(RuntimeError):
                self.collect({})
        self.assertFalse(collector.COLLECT_LOCK.locked())

    def widen(self, days, stored):
        self.stored.clear()
        if stored is not None:
            self.stored["backfill_horizon"] = str(stored)
        self.db.sql.clear()
        with Patched(collector, BACKFILL_DAYS=days):
            collector._widen_backfill()
        return bool(self.db.said("SET backfill_done = false")), self.stored.get("backfill_horizon")

    def test_a_longer_history_limit_resumes_finished_back_fills(self):
        self.assertEqual(self.widen(0, None), (True, str(10 ** 6)))       # first run: all history
        self.assertEqual(self.widen(0, 180), (True, str(10 ** 6)))        # 180 days -> all history
        self.assertEqual(self.widen(365, 180), (True, "365"))

    def test_the_same_or_a_shorter_limit_leaves_finished_back_fills_alone(self):
        self.assertEqual(self.widen(180, 180), (False, "180"))
        self.assertEqual(self.widen(180, 10 ** 6), (False, "180"))        # shorter: only the mark moves down
        self.assertEqual(self.widen(365, 180), (True, "365"))             # so raising it again resumes


class SortEndpoints(unittest.TestCase):
    def setUp(self):
        self.db = Db()
        p = Patched(aisort, db=self.db, log=lambda *a, **k: None)
        p.__enter__()
        self.addCleanup(p.__exit__)

    def test_start_runs_one_pass_that_lets_go_of_the_sender_when_it_ends(self):
        ran, test = [], self

        class Thread:   # runs the pass at once, here
            def __init__(self, target, args=(), daemon=None):
                self.target, self.args = target, args

            def start(self):
                test.assertIs(aisort._SORT_RUNS["a@shop.com"], self.args[3])   # owned while it runs
                self.target(*self.args)
        with Patched(aisort, threading=types.SimpleNamespace(Thread=Thread), ACC=Accounts("me@x.com"),
                     gmail_list=lambda *a: [], _ai_sort_ids=lambda *a: ran.append(a) or 0):
            aisort.start_ai_sort("a@shop.com", "keep receipts", "delete")
        self.assertEqual(len(ran), 1)
        self.assertNotIn("a@shop.com", aisort._SORT_RUNS)
        self.assertIn("status = 'active'", self.db.said("UPDATE unified.ai_sort SET")[-1][0])

    def test_status_lists_every_sort_and_stop_removes_the_one_named(self):
        self.db.on("SELECT addr, rule, action, status, done, total, kept FROM unified.ai_sort",
                   [("a@shop.com", "keep receipts", "delete", "sorting", 40, 120, 3)])
        self.assertEqual(aisort.ai_sort_status({}), {"a@shop.com": {"rule": "keep receipts", "action": "delete",
                                                                    "status": "sorting", "done": 40, "total": 120,
                                                                    "kept": 3}})
        self.assertEqual(aisort.stop_ai_sort({"addr": "  A@Shop.com "}), {"ok": True})
        self.assertEqual(self.db.said("DELETE FROM unified.ai_sort")[-1][1], ("a@shop.com",))

    def test_the_preview_pairs_each_verdict_with_its_email(self):
        items = [{"id": "m1", "subject": "Order shipped", "snippet": "x", "fromAddr": "a@shop.com"},
                 {"id": "m2", "subject": "SALE", "snippet": "y", "fromAddr": "A@Shop.com"}]
        asked = []
        with Patched(aisort, sender_recent=lambda q: asked.append(q) or {"items": items},
                     ai=types.SimpleNamespace(check_rule=lambda rule: rule,
                                                 classify=lambda rule, xs: [x[0].startswith("Order") for x in xs])):
            got = aisort.classify_preview({"addr": "a@shop.com", "rule": "keep orders"})
        self.assertEqual(got, {"verdicts": {"m1": True, "m2": False}})
        self.assertEqual(asked, [{"addr": ["a@shop.com"], "n": ["20"]}])

    def test_a_preview_without_a_rule_or_without_ai_reads_no_mail(self):
        import ai
        asked = []
        with Patched(aisort, sender_recent=lambda q: asked.append(q) or {"items": []}):
            with Patched(ai, KEY="k"):
                for rule in (None, "", "  \n "):
                    with self.assertRaises(ValueError):
                        aisort.classify_preview({"addr": "a@shop.com", "rule": rule})
            with Patched(ai, KEY=""), self.assertRaises(PermissionError):
                aisort.classify_preview({"addr": "a@shop.com", "rule": "keep orders"})
        self.assertEqual(asked, [])   # up to 20 emails per account were read from Gmail before it was refused



class NewMailSort(unittest.TestCase):
    """aisort.ai_sort_new, every collector run: new inbox mail of each AI-sorted sender judged by its rule."""

    def setUp(self):
        import ai
        self.ai, self.db, self.logged, self.judged = ai, Db(), [], []
        self.db.on("FROM unified.ai_sort", [("a@shop.com", "keep orders", "archive", 0),
                                            ("b@shop.com", "keep orders", "archive", 0),
                                            ("c@shop.com", "keep orders", "archive", 0)])
        p = Patched(aisort, db=self.db, ACC=Accounts("me@x.com"), resume_ai_sorts=lambda: None,
                    is_protected=lambda addr, *a: False, own_address=lambda addr: False,
                    gmail_list=lambda acc, path, key, n: [{"id": "m1"}],
                    log=lambda kind, msg, account=None: self.logged.append((kind, msg)))
        p.__enter__()
        self.addCleanup(p.__exit__)

    def run_with(self, outcome):
        def judge(addr, rule, action, pairs, *a):
            self.judged.append(addr)
            r = outcome.get(addr, 0)
            if isinstance(r, Exception):
                raise r
            return r
        with Patched(aisort, _ai_sort_ids=judge):
            aisort.ai_sort_new()

    def test_a_failing_sender_does_not_stop_the_others(self):
        self.run_with({"a@shop.com": RuntimeError("Gmail POST /messages/batchModify: 400 bad")})
        self.assertEqual(self.judged, ["a@shop.com", "b@shop.com", "c@shop.com"])
        self.assertEqual(len(self.db.said("UPDATE unified.ai_sort SET last_ts")), 2)   # not for the failed one

    def test_an_ai_provider_that_is_down_is_not_asked_again_for_every_sender_in_the_run(self):
        self.run_with({"a@shop.com": self.ai.AITransient("AI request failed after 3 tries: 503 busy")})
        self.assertEqual(self.judged, ["a@shop.com"])   # each further sender would cost retries, waits and calls
        self.assertEqual(self.db.said("UPDATE unified.ai_sort SET last_ts"), [])   # all left for the next run
        self.assertIn("AI provider", " ".join(m for _, m in self.logged))

    def test_a_protected_sender_refusal_is_not_taken_for_the_daily_limit(self):
        self.run_with({"a@shop.com": PermissionError("a@shop.com is protected: AI sort paused")})
        self.assertEqual(self.judged, ["a@shop.com", "b@shop.com", "c@shop.com"])

    def test_the_daily_ai_limit_ends_the_run_too(self):
        self.run_with({"a@shop.com": self.ai.AILimit("daily AI limit reached (400 calls; AI_MAX_CALLS_PER_DAY)")})
        self.assertEqual(self.judged, ["a@shop.com"])


if __name__ == "__main__":
    unittest.main()
