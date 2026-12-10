"""Gmail filters are the automation state: every filter the app creates is on record (unified.filter), and Protect,
Keep, Reset and a re-applied plan remove exactly the recorded ones, never a filter made by hand in Gmail."""
import os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import cleanup  # noqa: E402
from fakes import Accounts, Db, Gmail, Patched  # noqa: E402

S = "deals@shop.com"
HAND_MADE = {"id": "H1", "criteria": {"from": S}, "action": {"addLabelIds": ["TRASH"]}}


class World(unittest.TestCase):
    """cleanup.* wired to an in-memory database and Gmail with two accounts that both get mail from deals@shop.com."""

    def setUp(self):
        self.db, self.g, self.acc = Db(), Gmail(), Accounts("me@x.com", "two@x.com")
        self.db.on("SELECT DISTINCT account_id FROM unified.msg", [("acc1",), ("acc2",)]).on("DISTINCT ON (account_id)", [])
        self.p = Patched(cleanup, db=self.db, gmail=self.g, ACC=self.acc, log=lambda *a, **k: None,
                         gmail_list=lambda a, path, key, limit: self.g(a, path).get(key, []),
                         label_id=lambda a, name, create=True: "Label_Q")
        self.p.__enter__()
        self.addCleanup(self.p.__exit__)

    def kinds(self, acc="acc1"):
        return sorted(f[3] for f in self.db.filters if f[0] == acc)

    def live(self, acc="acc1"):
        return [f["id"] for f in self.g.filters.get(acc, [])]


class Recorded(World):
    def test_every_filter_the_app_creates_is_recorded(self):
        for act, kinds in (("block", ["trash"]), ("autoarchive", ["archive"]), ("quarantine", ["quarantine"]),
                           ("unsub_delete", ["trash"]), ("star", ["star"])):
            self.db.filters, self.g.filters = [], {}
            r = cleanup.sender_action({"addr": S, "action": act})
            self.assertTrue(all(x["ok"] for x in r["results"]), r)
            for acc in ("acc1", "acc2"):
                self.assertEqual(self.kinds(acc), kinds, act)
                self.assertEqual(sorted(f[1] for f in self.db.filters if f[0] == acc), sorted(self.live(acc)), act)

    def test_keep_words_record_the_trash_filter_and_its_star_filter(self):
        cleanup.sender_action({"addr": S, "action": "block", "keep": ["order"]})
        self.assertEqual(self.kinds(), ["keep_star", "trash"])
        crit = {f["id"]: f["criteria"] for f in self.g.filters["acc1"]}
        self.assertIn({"from": S, "negatedQuery": "subject:(order)"}, crit.values())
        self.assertIn({"from": S, "query": "subject:(order)"}, crit.values())

    def test_a_filter_that_cannot_be_recorded_is_taken_back(self):
        def broken(params):
            raise RuntimeError("database is down")
        self.db.on("INSERT INTO unified.filter", broken)
        with self.assertRaises(RuntimeError):
            cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        self.assertEqual(self.live(), [])

    def test_an_identical_filter_made_by_hand_is_not_claimed(self):
        self.g.filters["acc1"] = [dict(HAND_MADE)]
        self.assertIsNone(cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash"))
        self.assertEqual(self.db.filters, [])


    def test_a_filter_made_by_a_first_try_whose_answer_was_lost_is_recorded(self):
        real = self.g

        def lost_answer(acc, path, method="GET", body=None, retry=True):
            if path == "/settings/filters" and method == "POST":
                real(acc, path, method, body)          # Gmail makes it; its answer is lost and the request repeated
                try:
                    return real(acc, path, method, body)
                except RuntimeError as e:
                    e.retried = True
                    raise
            return real(acc, path, method, body)
        with Patched(cleanup, gmail=lost_answer):
            fid = cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash", keep="subject:(x)")
        self.assertEqual(fid, "F1")
        self.assertEqual([(f[1], f[2], f[3]) for f in self.db.filters], [("F1", S, "trash")])

    def test_a_repeat_answered_exists_does_not_claim_a_filter_made_by_hand(self):
        self.g.filters["acc1"] = [dict(HAND_MADE)]
        real = self.g

        def repeated(acc, path, method="GET", body=None, retry=True):
            if path == "/settings/filters" and method == "POST":
                try:   # the first try did nothing (or its effect is unknown); the repeat meets the hand-made filter
                    return real(acc, path, method, body)
                except RuntimeError as e:
                    e.retried = True
                    raise
            return real(acc, path, method, body)
        with Patched(cleanup, gmail=repeated):
            self.assertIsNone(cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash"))
        self.assertEqual(self.db.filters, [])
        self.assertEqual(cleanup.remove_app_filters("acc1", S), 0)
        self.assertEqual(self.live(), ["H1"])


class Dropped(World):
    """The POST that makes a filter gets no answer at all (reset, timeout): Gmail may have made it."""

    def setUp(self):
        super().setUp()
        import gmailops
        self.waits = []
        p = Patched(gmailops, _claim_wait=self.waits.append)
        p.__enter__()
        self.addCleanup(p.__exit__)

    def test_a_filter_that_lands_a_moment_late_is_still_recorded(self):
        real, gets = self.g, []

        def gmail(acc, path, method="GET", body=None, retry=True):
            if path == "/settings/filters" and method == "POST":
                self.posted = body
                raise TimeoutError("read timed out")
            if path == "/settings/filters" and method == "GET":
                gets.append(1)
                if len(gets) == 3:   # Gmail finishes the timed-out POST after the first look
                    real(acc, path, "POST", self.posted)
            return real(acc, path, method, body)
        with Patched(cleanup, gmail=gmail):
            fid = cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        self.assertEqual(fid, "F1")
        self.assertEqual(self.waits, [2])
        self.assertEqual([(f[1], f[3], f[4]) for f in self.db.filters], [("F1", "trash", " (claimed)")])

    def dropping(self, made):
        real = self.g

        def gmail(acc, path, method="GET", body=None, retry=True):
            if path == "/settings/filters" and method == "POST":
                if made:
                    real(acc, path, method, body)
                raise TimeoutError("read timed out")
            return real(acc, path, method, body)
        return Patched(cleanup, gmail=gmail)

    def test_a_filter_made_before_the_connection_dropped_is_recorded(self):
        with self.dropping(made=True):
            fid = cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        self.assertEqual(fid, "F1")
        self.assertEqual([(f[1], f[2], f[3]) for f in self.db.filters], [("F1", S, "trash")])
        self.assertEqual(cleanup.remove_app_filters("acc1", S), 1)   # so Protect, Keep and Reset can remove it
        self.assertEqual(self.live(), [])

    def test_nothing_made_means_the_error_stands_and_nothing_is_recorded(self):
        with self.dropping(made=False), self.assertRaises(TimeoutError):
            cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        self.assertEqual(self.db.filters, [])
        self.assertEqual(self.waits, [2, 5])     # looked again twice before giving up

    def test_a_matching_filter_that_was_there_before_is_not_claimed(self):
        self.g.filters["acc1"] = [dict(HAND_MADE)]
        with self.dropping(made=False), self.assertRaises(TimeoutError):
            cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        self.assertEqual(self.db.filters, [])

    def test_a_filter_with_other_criteria_is_not_claimed(self):
        real = self.g

        def gmail(acc, path, method="GET", body=None, retry=True):
            if path == "/settings/filters" and method == "POST":   # someone else's filter appears meanwhile
                real(acc, path, method, {"criteria": {"from": S, "query": "x"}, "action": body["action"]})
                raise ConnectionResetError()
            return real(acc, path, method, body)
        with Patched(cleanup, gmail=gmail), self.assertRaises(ConnectionResetError):
            cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        self.assertEqual(self.db.filters, [])


class OneAtATime(World):
    def test_filters_for_one_sender_are_made_one_at_a_time(self):
        import gmailops
        real, held = self.g, []

        def gmail(acc, path, method="GET", body=None, retry=True):
            if method == "POST":
                held.append((gmailops.sender_busy(acc, S.upper()), gmailops.sender_busy(acc, "other@x.com")))
            return real(acc, path, method, body)
        with Patched(cleanup, gmail=gmail):
            cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        self.assertEqual(held, [(True, False)])
        self.assertEqual(gmailops._filter_locks, {})        # nobody needs it any more: the entry is gone

    def test_two_actions_on_one_sender_at_once_leave_one_set_of_filters(self):
        # Block and Auto-archive from two tabs: each removes the old filters, then makes its own. Interleaved as
        # remove, remove, create, create, both filters stayed; as one step per action, the second replaces the first
        import gmailops, threading, time
        self.db.on("SELECT DISTINCT account_id FROM unified.msg", [("acc1",)])
        real, first_post, go = self.g, threading.Event(), threading.Event()

        def gmail(acc, path, method="GET", body=None, retry=True):
            if path == "/settings/filters" and method == "POST" and not first_post.is_set():
                first_post.set()
                go.wait(5)          # the first action is held here, between its remove and its create
            return real(acc, path, method, body)
        out = []
        with Patched(cleanup, gmail=gmail):
            a = threading.Thread(target=lambda: out.append(cleanup.sender_action({"addr": S, "action": "block"})))
            a.start()
            first_post.wait(5)
            b = threading.Thread(target=lambda: out.append(cleanup.sender_action({"addr": S, "action": "autoarchive"})))
            b.start()
            time.sleep(0.3)         # the second action gets as far as it can
            go.set()
            a.join(5)
            b.join(5)
        self.assertTrue(all(r["results"][0]["ok"] for r in out), out)
        mine = [f for f in self.g.filters["acc1"] if f["criteria"]["from"] == S]
        self.assertEqual(len(mine), 1, mine)
        self.assertEqual(self.kinds(), ["archive"])
        self.assertEqual(gmailops._filter_locks, {})


class BoundedWait(World):
    """Every path that replaces a sender's filters takes its lock, and nobody waits for it without limit: after
    SENDER_WAIT seconds that sender is skipped and the answer says another action is still running."""

    def setUp(self):
        super().setUp()
        import gmailops
        p = Patched(gmailops, SENDER_WAIT=0.2)
        p.__enter__()
        self.addCleanup(p.__exit__)

    def holding(self, acc, addr):
        """A context in which another thread holds acc/addr's lock."""
        import contextlib, threading, gmailops
        got, done = threading.Event(), threading.Event()

        def hold():
            with gmailops._sender_lock(acc, addr, wait=5):
                got.set()
                done.wait(5)

        @contextlib.contextmanager
        def ctx():
            t = threading.Thread(target=hold)
            t.start()
            got.wait(5)
            try:
                yield
            finally:
                done.set()
                t.join(5)
        return ctx()

    def test_a_wait_for_a_busy_sender_ends(self):
        import gmailops, time
        with self.holding("acc1", S):
            t = time.monotonic()
            with self.assertRaises(gmailops.SenderBusy):
                with gmailops._sender_lock("acc1", S.upper()):
                    pass
            self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(gmailops._filter_locks, {})

    def test_a_sender_action_skips_an_account_where_another_action_is_running(self):
        with self.holding("acc1", S):
            r = cleanup.sender_action({"addr": S, "action": "block"})
        by = {x["email"]: x for x in r["results"]}
        self.assertFalse(by["me@x.com"]["ok"])
        self.assertIn("another action on this sender is still running", by["me@x.com"]["note"])
        self.assertTrue(by["two@x.com"]["ok"])
        self.assertEqual(self.kinds("acc1"), [])
        self.assertEqual(self.kinds("acc2"), ["trash"])

    def test_ai_mode_apply_does_not_replace_filters_another_action_is_working_on(self):
        cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        cleanup._filter("acc2", S, cleanup.TRASH_FILTER, "trash")
        removed = []
        real = self.g

        def gmail(acc, path, method="GET", body=None, retry=True):
            if method == "DELETE":
                removed.append(acc)
            return real(acc, path, method, body)
        with Patched(cleanup, gmail=gmail, start_ai_sort=lambda *a: None), self.holding("acc1", S):
            r = cleanup.apply_plan({"addr": S, "groups": [], "default": "delete", "mode": "ai", "rule": "keep receipts"})
        self.assertEqual(removed, ["acc2"])
        self.assertIn("could not be removed in me@x.com", r["results"][0]["note"])
        self.assertFalse(r["results"][0]["ok"])
        # the plan stays open to apply again, as a word plan does
        self.assertEqual(self.db.said("UPDATE unified.ai_plan SET status")[-1][1], ("partial", S))
        with Patched(cleanup, start_ai_sort=lambda *a: None):
            r = cleanup.apply_plan({"addr": S, "groups": [], "default": "delete", "mode": "ai", "rule": "keep receipts"})
        self.assertTrue(r["results"][0]["ok"])
        self.assertEqual(self.db.said("UPDATE unified.ai_plan SET status")[-1][1], ("applied", S))

    def test_an_ai_plan_with_a_blank_rule_is_refused_before_anything_changes(self):
        # a rule of only spaces or line breaks is no rule: the AI would judge every email by nothing, and the default
        # action (here Trash) would take whatever it did not keep
        cleanup._filter("acc1", S, cleanup.TRASH_FILTER, "trash")
        started = []
        with Patched(cleanup, start_ai_sort=lambda *a: started.append(a)):
            for rule in ("   ", "\n\t ", " \u00a0 "):
                with self.assertRaises(ValueError):
                    cleanup.apply_plan({"addr": S, "groups": [], "default": "delete", "mode": "ai", "rule": rule})
        self.assertEqual((started, self.db.said("unified.ai_sort")), ([], []))
        self.assertEqual(self.kinds("acc1"), ["trash"])   # its old filters were not taken away either

    def test_a_word_plan_with_a_busy_account_stays_partly_applied(self):
        with self.holding("acc1", S):
            r = cleanup.apply_plan({"addr": S, "groups": [], "default": "archive"})
        self.assertTrue(r["partial"])
        self.assertEqual(self.db.said("UPDATE unified.ai_plan SET status")[-1][1], ("partial", S))

    def test_bulk_protect_skips_a_sender_another_action_is_working_on(self):
        logged = []
        self.db.protected = {S, "news@other.com"}
        with Patched(cleanup, log=lambda kind, text, *a: logged.append(text)), self.holding("acc1", S):
            cleanup._protect_in_gmail([S, "news@other.com"])
        self.assertEqual(self.kinds("acc1"), ["never_spam"])          # news@other.com only
        self.assertEqual(self.kinds("acc2"), ["never_spam", "never_spam"])
        self.assertTrue(any("skipped 1 sender(s)" in t and S in t for t in logged), logged)

    def test_protect_says_where_its_filters_were_not_changed(self):
        with self.holding("acc2", S):
            r = cleanup.sender_action({"addr": S, "action": "protect"})
        self.assertIn("Gmail filters not changed in two@x.com", r["results"][0]["note"])
        self.assertEqual(self.kinds("acc1"), ["never_spam"])
        self.assertEqual(self.kinds("acc2"), [])


class ProtectFailures(World):
    """Protect must not say "protected" while Zero Sum's own Trash filter still runs in Gmail: a failed or
    interrupted filter removal is reported and kept pending until a later run finishes it."""

    def setUp(self):
        super().setUp()
        for acc in ("acc1", "acc2"):
            cleanup._filter(acc, S, cleanup.TRASH_FILTER, "trash")
        self.fail_for = set()   # (account, substring of the path) that answer 500
        real = self.g

        def gmail(acc, path, method="GET", body=None, retry=True):
            if any(acc == a and part in path and method == "DELETE" for a, part in self.fail_for):
                raise RuntimeError(f"Gmail DELETE {path}: 500 Internal error")
            return real(acc, path, method, body, retry)
        self.p2 = Patched(cleanup, gmail=gmail)
        self.p2.__enter__()
        self.addCleanup(self.p2.__exit__)
        self.pending, self.tries, self.age = {}, {}, 10 ** 6   # (key, account) -> error / attempts; seconds since last try

        def upsert(sql, p):
            k = (p[0], p[1])
            self.tries[k] = 0 if k not in self.pending or "attempts = 0" in sql else self.tries[k] + 1
            self.pending[k] = p[2]
            return []

        def update(p):
            if (p[1], p[2]) in self.pending:
                self.pending[(p[1], p[2])] = p[0]
            return []
        real_execute = self.db.execute
        self.db.on("INSERT INTO unified.protect_pending (key, account_id, error) VALUES", lambda p: [])
        self.db.execute = lambda sql, params=None: (upsert(sql, params) if "INSERT INTO unified.protect_pending (key, "
                                                    "account_id, error) VALUES" in sql else None) or real_execute(sql, params)
        self.db.on("UPDATE unified.protect_pending SET error", update)

        def delete(p):
            self.pending.pop((p[0], p[1]), None)
            self.tries.pop((p[0], p[1]), None)
            return []
        self.db.on("DELETE FROM unified.protect_pending WHERE key = %s AND account_id", delete)
        self.db.on("SELECT key, account_id, attempts", lambda p: [(k, a, self.tries.get((k, a), 0), self.age)
                                                                   for k, a in sorted(self.pending)])
        self.db.on("SELECT key, account_id, error, attempts", lambda p: [(k, a, e, self.tries.get((k, a), 0))
                                                                          for (k, a), e in sorted(self.pending.items())])

    def test_single_protect_reports_the_account_where_the_trash_filter_stayed(self):
        self.fail_for = {("acc2", "/settings/filters/")}
        r = cleanup.sender_action({"addr": S, "action": "protect"})
        self.assertFalse(r["results"][0]["ok"])
        self.assertIn("Gmail filters not changed in two@x.com", r["results"][0]["note"])
        self.assertIn("trash", self.kinds("acc2"))                # still on record, so a retry can remove it
        self.assertEqual(list(self.pending), [(S, "acc2")])
        self.fail_for = set()                                     # Gmail answers again: the next run finishes it
        self.db.protected.add(S)
        cleanup.retry_protect()
        self.assertEqual(self.kinds("acc2"), ["never_spam"])
        self.assertEqual(self.pending, {})

    def test_bulk_protect_goes_on_after_a_failing_sender_and_keeps_it_pending(self):
        cleanup._filter("acc1", "news@other.com", cleanup.TRASH_FILTER, "trash")
        self.fail_for = {("acc1", "/settings/filters/F1")}        # S's trash filter in acc1
        self.db.protected = {S, "news@other.com"}
        cleanup._protect_in_gmail([S, "news@other.com"])
        self.assertEqual(self.kinds("acc1"), ["never_spam", "trash"])   # news@other.com done, S's trash still there
        self.assertEqual(self.kinds("acc2"), ["never_spam", "never_spam"])
        self.assertEqual(list(self.pending), [(S, "acc1")])

    def test_a_retry_drops_senders_unprotected_since_and_unlinked_accounts(self):
        self.pending = {(S, "acc1"): "x", ("gone@else.com", "acc1"): "x", (S, "acc9"): "x"}
        self.db.protected = {S}
        cleanup.retry_protect()
        self.assertEqual(self.pending, {})
        self.assertEqual(self.kinds("acc1"), ["never_spam"])

    def test_retries_back_off_and_give_up_after_protect_tries(self):
        self.db.protected = {S}
        self.fail_for = {("acc1", "/settings/filters/")}
        self.pending, self.tries = {(S, "acc1"): "500"}, {(S, "acc1"): 3}
        self.age = 15 * 60 * 2 ** 3 - 1                           # not yet due after a third failed try
        cleanup.retry_protect()
        self.assertEqual(self.g.changes("/settings/filters/"), [])
        self.age += 1
        cleanup.retry_protect()
        self.assertEqual(self.tries[(S, "acc1")], 4)              # tried, failed again, counted
        self.tries[(S, "acc1")] = cleanup.PROTECT_TRIES
        self.age = 10 ** 9
        self.g.calls.clear()
        cleanup.retry_protect()
        self.assertEqual(self.g.calls, [])                        # given up: no more Gmail calls
        self.assertEqual([p["gaveUp"] for p in cleanup.protect_pending_list()], [True])
        self.fail_for = set()
        cleanup.sender_action({"addr": S, "action": "protect"})   # protecting it again finishes it
        self.assertEqual(self.pending, {})

    def test_a_sender_unprotected_while_a_retry_waited_is_left_alone(self):
        self.db.protected = set()                                 # unprotected (and blocked) after the retry was listed
        self.pending = {(S, "acc1"): "x"}
        cleanup._protect_account(self.acc.list()[0], [S])
        self.assertEqual(self.kinds("acc1"), ["trash"])           # the new Trash filter stays, no never-spam added
        self.assertEqual(self.pending, {})

    def test_a_retry_leaves_pairs_a_running_protect_owns_and_busy_does_not_bring_back_a_finished_one(self):
        import actions
        self.db.protected = {S}
        self.pending = {(S, "acc1"): "not done yet"}
        self.g.calls.clear()
        with actions._Owning([(S, "acc1")]):
            cleanup.retry_protect()
        self.assertEqual(self.g.changes("/settings/filters"), [])
        self.pending = {}                                          # the other run finished and removed the entry
        def busy(acc, key, wait=None):
            raise cleanup.SenderBusy(key)
        with Patched(actions, _sender_lock=busy):
            self.assertEqual(cleanup._protect_account(self.acc.list()[0], [S])[2], [S])
        self.assertEqual(self.pending, {})                         # a busy sender is not recorded again

    def test_bulk_protect_puts_every_sender_on_record_before_the_background_work(self):
        started, db = [], self.db

        class Thread:
            def __init__(self, target, args, daemon):
                pass

            def start(self):
                started.append(len(db.said("INSERT INTO unified.protect_pending (key, account_id, error) SELECT")))
        import actions
        with Patched(actions.threading, Thread=Thread):
            cleanup.protect_many({"text": f"{S}\nnews@other.com"})
        self.assertEqual(started, [2])                            # one statement per account, both before the start


class Removed(World):
    def setUp(self):
        super().setUp()
        for act in ("block", "autoarchive", "quarantine"):   # three generations of automation, recorded
            cleanup._filter("acc1", S, {"block": cleanup.TRASH_FILTER, "autoarchive": cleanup.ARCHIVE_FILTER,
                                        "quarantine": {"addLabelIds": ["Label_Q"], "removeLabelIds": ["INBOX"]}}[act],
                            {"block": "trash", "autoarchive": "archive", "quarantine": "quarantine"}[act], keep="subject:(x)")
        cleanup._filter("acc1", "other@else.com", cleanup.TRASH_FILTER, "trash")
        self.g.filters["acc1"].append(dict(HAND_MADE))   # same sender, made by hand in Gmail
        self.g.calls.clear()

    def deleted(self):
        return [c[1].rsplit("/", 1)[-1] for c in self.g.calls if c[2] == "DELETE"]

    def test_protect_removes_archive_and_quarantine_filters_too_and_nothing_else(self):
        r = cleanup.sender_action({"addr": S, "action": "protect"})
        self.assertEqual(sorted(self.deleted()), ["F1", "F2", "F3"])
        self.assertIn("H1", self.live())                       # the hand-made filter is never deleted
        self.assertIn("F4", self.live())                       # another sender's filter stays
        self.assertEqual(self.kinds(), ["never_spam", "trash"])   # other@else.com's trash + the new never-spam
        self.assertIn("not made by Zero Sum", r["results"][0]["note"])   # ... but the user is told about H1

    def test_protecting_a_domain_covers_its_senders(self):
        cleanup.sender_action({"addr": "@shop.com", "action": "protect"})
        self.assertEqual(sorted(self.deleted()), ["F1", "F2", "F3"])

    def test_protect_removes_the_filters_of_every_spelling_it_protects(self):
        # is_protected counts deals+promo@shop.com (and for Gmail the dotted spellings) as the protected sender, so
        # Zero Sum's own Trash filter for that spelling must go too: it would keep trashing a protected sender's mail
        cleanup._filter("acc1", "deals+promo@shop.com", cleanup.TRASH_FILTER, "trash")
        cleanup._filter("acc1", "j.doe@gmail.com", cleanup.TRASH_FILTER, "trash")
        self.g.calls.clear()
        cleanup.sender_action({"addr": S, "action": "protect"})
        cleanup.sender_action({"addr": "jdoe@googlemail.com", "action": "protect"})
        self.assertEqual(sorted(self.deleted()), ["F1", "F2", "F3", "F5", "F6"])
        self.assertIn("F4", self.live())                       # another sender's filter stays
        self.assertIn("H1", self.live())

    def test_bulk_protect_removes_the_filters_of_every_spelling_it_protects(self):
        cleanup._filter("acc1", "deals+promo@shop.com", cleanup.TRASH_FILTER, "trash")
        self.g.calls.clear()
        self.db.on("SELECT key FROM unified.protected", [(S,)])
        cleanup._protect_account({"id": "acc1", "email": "me@x.com"}, [S])
        self.assertEqual(sorted(self.deleted()), ["F1", "F2", "F3", "F5"])

    def test_protect_tells_about_a_hand_made_filter_for_another_spelling_it_protects(self):
        # a Trash filter made by hand for deals+promo@shop.com goes on trashing mail is_protected counts as the
        # protected deals@shop.com's: it is left in place, but the user must be told, as for one for deals@ itself
        self.g.filters["acc1"] = [f for f in self.g.filters["acc1"] if f["id"] != "H1"]
        self.g.filters["acc1"].append({"id": "H2", "criteria": {"from": "deals+promo@shop.com"},
                                       "action": {"removeLabelIds": ["INBOX"]}})
        self.g.filters["acc1"].append({"id": "H3", "criteria": {"from": "j.doe@gmail.com"}, "action": {"addLabelIds": ["TRASH"]}})
        r = cleanup.sender_action({"addr": S, "action": "protect", "accounts": ["acc1"]})
        self.assertIn(cleanup.FOREIGN_NOTE.format(n=1), r["results"][0]["note"])
        self.assertEqual(cleanup.foreign_filters("acc1", ["jdoe@googlemail.com"], same_mailbox=True), 1)
        self.assertEqual(cleanup.foreign_filters("acc1", [S, "jdoe@gmail.com"], same_mailbox=True), 2)
        self.assertEqual(cleanup.foreign_filters("acc1", S), 0)   # Keep and Reset: the exact sender, as before
        self.assertIn("H2", self.live())                         # never deleted

    def test_a_hand_made_filter_for_the_senders_whole_domain_is_told_about(self):
        # from:@shop.com (or from:shop.com) in Gmail moves deals@shop.com's mail as well
        self.g.filters["acc1"] = [f for f in self.g.filters["acc1"] if f["id"] != "H1"]
        for i, who in enumerate(("@shop.com", "Shop.com", "@mail.shop.com", "@notshop.com", "@com")):
            self.g.filters["acc1"].append({"id": f"D{i}", "criteria": {"from": who}, "action": {"addLabelIds": ["TRASH"]}})
        self.assertEqual(cleanup.foreign_filters("acc1", S), 2)
        r = cleanup.sender_action({"addr": S, "action": "protect", "accounts": ["acc1"]})
        self.assertIn(cleanup.FOREIGN_NOTE.format(n=2), r["results"][0]["note"])
        self.assertEqual(cleanup.foreign_filters("acc1", "@shop.com"), 3)   # a domain key covers its subdomains

    def test_block_and_keep_still_replace_only_the_exact_senders_filters(self):
        cleanup._filter("acc1", "deals+promo@shop.com", cleanup.TRASH_FILTER, "trash")
        self.g.calls.clear()
        cleanup.sender_action({"addr": S, "action": "keep", "accounts": ["acc1"]})
        self.assertNotIn("F5", self.deleted())

    def test_keep_and_reset_remove_every_kind(self):
        for act in ("keep", "reset"):
            self.setUp()
            r = cleanup.sender_action({"addr": S, "action": act, "accounts": ["acc1"]})
            self.assertEqual(sorted(self.deleted()), ["F1", "F2", "F3"], act)
            self.assertIn("H1", self.live())
            self.assertIn("3 filter(s) removed", r["results"][0]["note"])
            self.assertIn("not made by Zero Sum", r["results"][0]["note"])

    def test_reset_reaches_an_account_whose_history_was_dropped_by_block(self):
        self.db.on("SELECT DISTINCT account_id FROM unified.msg", [])   # Block deleted the sender's local rows
        cleanup.sender_action({"addr": S, "action": "reset"})
        self.assertEqual(sorted(self.deleted()), ["F1", "F2", "F3"])

    def test_a_new_action_replaces_the_old_filters_instead_of_stacking(self):
        cleanup.sender_action({"addr": S, "action": "block", "keep": ["gift"], "accounts": ["acc1"]})
        mine = [f for f in self.g.filters["acc1"] if f["criteria"]["from"] == S and f["id"] != "H1"]
        self.assertEqual(sorted(str(f["criteria"].get("negatedQuery") or f["criteria"].get("query")) for f in mine),
                         ["subject:(gift)", "subject:(gift)"])
        self.assertEqual(sorted(k for a, _, addr, k, _ in self.db.filters if addr == S), ["keep_star", "trash"])

    def test_a_reapplied_plan_replaces_its_filters(self):
        plan = {"addr": S, "default": "quarantine", "groups": [{"label": "Orders", "words": ["order"], "action": "keep"}]}
        self.db.on("SELECT DISTINCT account_id FROM unified.msg", [("acc1",)])
        cleanup.apply_plan(plan)
        first = [f for f in self.live() if f not in ("H1", "F4")]
        self.assertEqual(len(first), 2)
        plan["groups"][0]["words"], plan["default"] = ["receipt"], "archive"
        cleanup.apply_plan(plan)
        second = [f for f in self.live() if f not in ("H1", "F4")]
        self.assertEqual(len(second), 2)
        self.assertFalse(set(first) & set(second))
        self.assertEqual(sorted(k for a, _, addr, k, _ in self.db.filters if addr == S), ["archive", "keep_star"])
        self.assertIn("H1", self.live())

    def test_a_partly_applied_plan_stays_open_to_apply_again(self):
        import gmailops
        plan = {"addr": S, "default": "archive", "groups": []}
        self.db.on("SELECT DISTINCT account_id FROM unified.msg", [("acc1",)])
        status = lambda: [p[0] for s, p in self.db.said("UPDATE unified.ai_plan SET status")][-1]
        self.g.found["from:"] = ["ab0001", "ab0002"]
        self.g.meta = {"ab0001": S, "ab0002": S}
        with Patched(gmailops, BULK_LOOKUPS=1):
            self.assertTrue(cleanup.apply_plan(plan)["partial"])
        self.assertEqual(status(), "partial")
        self.assertFalse(cleanup.apply_plan(plan)["partial"])
        self.assertEqual(status(), "applied")

    def test_unstar_and_unprotect_remove_only_their_own_filter(self):
        cleanup.sender_action({"addr": S, "action": "star", "accounts": ["acc1"]})
        star = self.live()[-1]
        self.g.calls.clear()
        cleanup.sender_action({"addr": S, "action": "unstar", "accounts": ["acc1"]})
        self.assertEqual(self.deleted(), [star])
        cleanup._filter("acc1", "@shop.com", cleanup.NEVER_SPAM_FILTER, "never_spam")
        cleanup._filter("acc1", "vip@shop.com", cleanup.NEVER_SPAM_FILTER, "never_spam")
        dom, vip = self.live()[-2:]
        self.g.calls.clear()
        cleanup.sender_action({"addr": "@shop.com", "action": "unprotect"})
        self.assertEqual(self.deleted(), [dom])               # vip@shop.com is protected on its own: untouched
        self.assertIn(vip, self.live())

    def test_a_recorded_filter_already_deleted_in_gmail_is_forgotten_quietly(self):
        self.g.filters["acc1"] = [f for f in self.g.filters["acc1"] if f["id"] != "F1"]
        self.assertEqual(cleanup.remove_app_filters("acc1", S), 3)
        self.assertEqual([f for f in self.db.filters if f[2] == S], [])

    def test_releasing_a_sender_from_quarantine_removes_only_its_quarantine_filter(self):
        self.g.found['from:"' + S + '"'] = ["aa11bb"]
        cleanup.quarantine_action({"action": "release", "sender": S})
        self.assertEqual(self.deleted(), ["F3"])


class SenderAccounts(World):
    """A sender action reaches every linked account that knows the sender locally: its collected history
    (unified.msg), senders read from Gmail for mail the back-fill has not reached (unified.sender_seen), and filters on
    record (unified.filter). Rows of unlinked accounts are left out, and no live Gmail search is made to find more."""

    def setUp(self):
        super().setUp()
        self.acc = Accounts("me@x.com", "two@x.com", "three@x.com")
        p = Patched(cleanup, ACC=self.acc)
        p.__enter__()
        self.addCleanup(p.__exit__)
        self.db.on("SELECT DISTINCT account_id FROM unified.msg", [("acc1",)])   # history: acc1 only

    def test_history_senders_read_and_recorded_filters_all_count(self):
        self.db.seen[("acc2", "aa0001")] = S                 # read from Gmail earlier: acc2 gets its mail too
        self.db.seen[("acc3", "aa0002")] = "other@else.com"  # someone else's mail: not a reason to act in acc3
        self.assertEqual(cleanup.sender_accounts(S), ["acc1", "acc2"])
        self.db.filters.append(("acc3", "F9", S, "archive", "autoarchive"))   # an earlier action left a filter in acc3
        self.assertEqual(cleanup.sender_accounts(S), ["acc1", "acc2", "acc3"])

    def test_unlinked_accounts_are_never_returned(self):
        self.db.on("SELECT DISTINCT account_id FROM unified.msg", [("acc-gone",), ("acc1",)])
        self.db.seen[("acc-gone2", "aa0001")] = S
        self.db.filters.append(("acc-gone3", "F9", S, "trash", "block"))
        self.assertEqual(cleanup.sender_accounts(S), ["acc1"])

    def test_block_makes_a_filter_in_an_account_known_only_from_a_sender_read(self):
        self.db.seen[("acc2", "aa0001")] = S
        r = cleanup.sender_action({"addr": S, "action": "block"})
        self.assertEqual(sorted(x["email"] for x in r["results"]), ["me@x.com", "two@x.com"])
        self.assertTrue([f for f in self.db.filters if f[0] == "acc2" and f[2] == S and f[3] == "trash"])
        self.assertFalse([f for f in self.db.filters if f[0] == "acc3"])
        self.assertEqual([c for c in self.g.calls if c[0] == "acc3"], [])   # an account that never saw it: untouched

    def test_no_gmail_search_is_made_to_find_the_accounts(self):
        self.g.reads.clear()
        cleanup.sender_accounts(S)
        self.assertEqual(self.g.reads, [])
        self.assertEqual(self.g.calls, [])


class Adoption(World):
    def setUp(self):
        super().setUp()
        q = {"addLabelIds": ["Label_Q"], "removeLabelIds": ["INBOX"]}
        self.g.filters["acc1"] = [
            dict(HAND_MADE),                                                                       # status: evidence
            {"id": "A2", "criteria": {"from": "news@a.com", "negatedQuery": "subject:(order OR gift)"}, "action": q},
            {"id": "A3", "criteria": {"from": "nostatus@b.com"}, "action": {"removeLabelIds": ["INBOX"]}},
            {"id": "A4", "criteria": {"from": "@bank.com"}, "action": {"removeLabelIds": ["SPAM"]}},
            {"id": "X1", "criteria": {"from": S, "hasAttachment": True}, "action": {"addLabelIds": ["TRASH"]}},
            {"id": "X2", "criteria": {"from": "a@a.com OR b@b.com"}, "action": {"addLabelIds": ["TRASH"]}},
            {"id": "X3", "criteria": {"from": S}, "action": {"addLabelIds": ["TRASH"], "forward": "x@y.com"}},
            {"id": "X4", "criteria": {"from": S, "query": "has:attachment"}, "action": {"addLabelIds": ["STARRED"]}},
            {"id": "X5", "criteria": {"from": "@unprotected.com"}, "action": {"removeLabelIds": ["SPAM"]}}]
        self.db.protected = {"@bank.com"}
        self.db.on('FROM "Newsletter"', [("acc1", S), ("acc1", "news@a.com")])
        self.before = [dict(f) for f in self.g.filters["acc1"]]

    def test_the_default_is_a_report_that_changes_nothing(self):
        rep = cleanup.adopt_filters({})["accounts"][0]
        self.assertEqual(self.db.filters, [])
        self.assertEqual(self.g.calls, [])
        self.assertEqual((rep["filters"], rep["other"], rep["adopted"]), (9, 5, 0))
        self.assertEqual({c["id"]: (c["kind"], c["adopt"]) for c in rep["candidates"]},
                         {"H1": ("trash", True), "A2": ("quarantine", True), "A3": ("archive", False),
                          "A4": ("never_spam", True)})

    def test_apply_records_only_exact_shapes_with_evidence_and_deletes_nothing(self):
        rep = cleanup.adopt_filters({"apply": True})["accounts"][0]
        self.assertEqual(rep["adopted"], 3)
        self.assertEqual(sorted((f[1], f[3], f[4]) for f in self.db.filters),
                         [("A2", "quarantine", "adopted"), ("A4", "never_spam", "adopted"), ("H1", "trash", "adopted")])
        self.assertEqual(self.g.calls, [])                    # no filter created, changed or deleted
        self.assertEqual(self.g.filters["acc1"], self.before)

    def test_running_it_again_adopts_nothing_new(self):
        cleanup.adopt_filters({"apply": True})
        rep = cleanup.adopt_filters({"apply": True})["accounts"][0]
        self.assertEqual((rep["recorded"], rep["adopted"], len(self.db.filters)), (3, 0, 3))

    def test_all_also_takes_exact_shapes_without_evidence_but_never_another_shape(self):
        cleanup.adopt_filters({"apply": True, "all": True})
        self.assertEqual(sorted(f[1] for f in self.db.filters), ["A2", "A3", "A4", "H1"])

    def test_one_account_failing_is_reported_not_fatal(self):
        def gmail(acc, path, method="GET", body=None):
            if acc == "acc2":
                raise RuntimeError("Gmail GET /settings/filters: 500 boom")
            return self.g(acc, path, method, body)
        with Patched(cleanup, gmail=gmail):
            out = cleanup.adopt_filters({})["accounts"]
        self.assertIn("500", out[1]["error"])
        self.assertEqual(len(out[0]["candidates"]), 4)


class ProtectedList(unittest.TestCase):
    def test_lists_protected_senders_in_key_order_with_iso_times(self):
        import datetime
        import actions
        at = datetime.datetime(2026, 12, 1, 9, 30, tzinfo=datetime.timezone.utc)
        db = Db().on("FROM unified.protected ORDER BY key", [("@shop.com", at), ("boss@x.com", at)])
        with Patched(actions, db=db):
            self.assertEqual(actions.protected_list(), [{"key": "@shop.com", "at": "2026-12-01T09:30:00+00:00"},
                                                        {"key": "boss@x.com", "at": "2026-12-01T09:30:00+00:00"}])
        self.assertIn("ORDER BY key", db.sql[0][0])


if __name__ == "__main__":
    unittest.main()
