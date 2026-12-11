"""claude-code/zs.py: the deterministic half of Zero Sum when it runs inside Claude Code instead of on a server."""
import io, json, os, sys, tempfile, unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "claude-code"))
import zs  # noqa: E402


def thread(tid, sender, subject, count=None, senders=None):
    msgs = [{"id": f"{tid}-{i}", "sender": s, "subject": subject} for i, s in enumerate(senders or [sender])]
    return {"id": tid, "messageCount": count or len(msgs), "messages": msgs}


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = self.path("state.json", json.loads(json.dumps(zs.STATE)))
        self.edit(lambda s: s["labels"].update(quarantine="Label_Q"))

    def tearDown(self):
        self.dir.cleanup()

    def path(self, name, data):
        p = os.path.join(self.dir.name, name)
        with open(p, "w") as f:
            json.dump(data, f)
        return p

    def read_state(self):
        with open(self.state) as f:
            return json.load(f)

    def edit(self, fn):
        s = self.read_state() if os.path.exists(self.state) else None
        fn(s)
        self.path("state.json", s)

    def run_zs(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            zs.main(list(argv))
        return json.loads(buf.getvalue())

    def plan(self, sender, plan):
        return self.run_zs("set-plan", "--state", self.state, "--sender", sender, self.path("p.json", plan))


class Plans(Case):
    def test_clean_plan_limits(self):
        p = zs.clean_plan({"mode": "words", "groups": [{"label": "x", "words": ["a"] * 9, "action": "keep"}] * 6
                           + [{"label": "bad", "words": ["z"], "action": "explode"}], "default": "nuke"})
        self.assertEqual(len(p["groups"]), 4)
        self.assertEqual(len(p["groups"][0]["words"]), 6)
        self.assertEqual(p["default"], "quarantine")

    def test_ai_mode_needs_a_rule(self):
        self.assertEqual(zs.clean_plan({"mode": "ai", "keep_rule": " "})["mode"], "words")
        self.assertEqual(zs.clean_plan({"mode": "ai", "keep_rule": "keep articles"})["mode"], "ai")

    def test_protected_sender_refuses_a_plan(self):
        self.run_zs("protect", "--state", self.state, "@bank.com")
        with self.assertRaises(SystemExit):
            self.plan("alerts@mail.bank.com", {"default": "delete"})

    def test_word_hit_is_whole_word(self):
        self.assertTrue(zs.word_hit("order", "Your ORDER shipped"))
        self.assertFalse(zs.word_hit("order", "Across the border"))
        self.assertTrue(zs.word_hit("gift card", "A gift  card for you"))


class Decide(Case):
    def test_first_group_wins_and_default(self):
        self.plan("Shop <deals@shop.com>", {"groups": [
            {"label": "Orders", "words": ["order", "receipt"], "action": "star"},
            {"label": "Points", "words": ["points"], "action": "archive"}], "default": "quarantine"})
        f = self.path("t.json", {"threads": [thread("1", "deals@shop.com", "Order receipt and points"),
                                             thread("2", "deals@shop.com", "Your points balance"),
                                             thread("3", "deals@shop.com", "50% off today")]})
        res = self.run_zs("decide", "--state", self.state, "--sender", "deals@shop.com", "inbox=" + f)
        got = {a["thread"]: a["action"] for a in res["actions"]}
        self.assertEqual(got, {"1": "star", "2": "archive", "3": "quarantine"})
        q = [a for a in res["actions"] if a["thread"] == "3"][0]["calls"]
        self.assertEqual(q[0], {"tool": "label_thread", "threadId": "3", "labelIds": ["Label_Q"]})
        self.assertEqual(q[1]["labelIds"], ["INBOX"])

    def test_mixed_and_partial_threads_are_skipped(self):
        self.plan("deals@shop.com", {"default": "delete"})
        f = self.path("t.json", {"threads": [
            thread("1", "deals@shop.com", "Re: help", senders=["deals@shop.com", "me@x.com"]),
            thread("2", "deals@shop.com", "Long", count=9)]})
        res = self.run_zs("decide", "--state", self.state, "--sender", "deals@shop.com", "inbox=" + f)
        self.assertEqual(res["actions"], [])
        self.assertEqual(len(res["skipped"]), 2)

    def test_unknown_place_is_not_moved(self):
        self.plan("deals@shop.com", {"default": "delete"})
        f = self.path("t.json", {"threads": [thread("1", "deals@shop.com", "Sale")]})
        res = self.run_zs("decide", "--state", self.state, "--sender", "deals@shop.com", f)
        self.assertEqual(res["actions"], [])
        self.assertIn("in:inbox", res["skipped"][0]["reason"])

    def test_archived_mail_is_not_archived_again(self):
        self.plan("deals@shop.com", {"default": "archive"})
        f = self.path("t.json", {"threads": [thread("1", "deals@shop.com", "Sale")]})
        res = self.run_zs("decide", "--state", self.state, "--sender", "deals@shop.com", "archived=" + f)
        self.assertEqual(res["actions"][0]["action"], "keep")
        self.assertEqual(res["actions"][0]["calls"], [])

    def test_sweep_only_touches_applied_plans(self):
        self.plan("a@x.com", {"default": "delete"})
        f = self.path("t.json", {"threads": [thread("1", "a@x.com", "hi")]})
        res = self.run_zs("decide", "--state", self.state, "inbox=" + f)
        self.assertEqual(res["actions"], [])
        self.assertEqual(res["unplanned"], {"a@x.com": 1})

    def test_protect_added_later_wins(self):
        self.plan("a@x.com", {"default": "delete"})
        self.edit(lambda s: s["plans"]["a@x.com"].update(status="applied"))
        self.run_zs("protect", "--state", self.state, "a@x.com")
        f = self.path("t.json", {"threads": [thread("1", "a@x.com", "hi")]})
        res = self.run_zs("decide", "--state", self.state, "inbox=" + f)
        self.assertEqual(res["actions"], [])
        self.assertEqual(res["skipped"][0]["reason"], "protected")

    def test_ai_mode_needs_verdicts(self):
        self.plan("t@travel.com", {"mode": "ai", "keep_rule": "keep articles", "default": "quarantine"})
        f = self.path("t.json", {"threads": [thread("1", "t@travel.com", "10 beaches"),
                                             thread("2", "t@travel.com", "Book now")]})
        res = self.run_zs("decide", "--state", self.state, "--sender", "t@travel.com", "inbox=" + f)
        self.assertEqual([n["thread"] for n in res["needs_verdict"]], ["1", "2"])
        v = self.path("v.json", {"keep": ["1"], "drop": ["2"]})
        res = self.run_zs("decide", "--state", self.state, "--sender", "t@travel.com", "--verdicts", v, "inbox=" + f)
        self.assertEqual({a["thread"]: a["action"] for a in res["actions"]}, {"1": "keep", "2": "quarantine"})

    def test_contradicting_verdicts_refused(self):
        self.plan("t@travel.com", {"mode": "ai", "keep_rule": "keep articles"})
        f = self.path("t.json", {"threads": [thread("1", "t@travel.com", "x")]})
        v = self.path("v.json", {"keep": ["1"], "drop": ["1"]})
        with self.assertRaises(SystemExit):
            self.run_zs("decide", "--state", self.state, "--sender", "t@travel.com", "--verdicts", v, "inbox=" + f)


class RecordUndo(Case):
    def test_record_then_undo_reverses(self):
        self.plan("deals@shop.com", {"default": "delete"})
        a = self.path("a.json", {"threads": [thread("1", "deals@shop.com", "Sale")]})
        b = self.path("b.json", {"threads": [thread("2", "deals@shop.com", "Old sale")]})
        dec = self.run_zs("decide", "--state", self.state, "--sender", "deals@shop.com", "inbox=" + a, "archived=" + b)
        self.run_zs("record", "--state", self.state, "--swept", "2026/12/11", self.path("d.json", dec))
        st = self.read_state()
        self.assertEqual(st["plans"]["deals@shop.com"]["status"], "applied")
        self.assertEqual(st["last_sweep"], "2026/12/11")
        res = self.run_zs("undo", "--state", self.state)
        self.assertEqual(res["calls"], [
            {"tool": "unlabel_thread", "threadId": "1", "labelIds": ["TRASH"]},
            {"tool": "label_thread", "threadId": "1", "labelIds": ["INBOX"]},
            {"tool": "unlabel_thread", "threadId": "2", "labelIds": ["TRASH"]}])
        self.assertEqual(self.read_state()["undo"], [])

    def test_failed_calls_are_not_recorded(self):
        self.plan("deals@shop.com", {"default": "archive"})
        f = self.path("t.json", {"threads": [thread("1", "deals@shop.com", "Sale")]})
        dec = self.run_zs("decide", "--state", self.state, "--sender", "deals@shop.com", "inbox=" + f)
        dec["actions"][0]["failed"] = True
        self.assertEqual(self.run_zs("record", "--state", self.state, self.path("d.json", dec))["recorded"], 0)

    def test_act_release_and_clear_quarantine(self):
        self.run_zs("protect", "--state", self.state, "keep@x.com")
        f = self.path("q.json", {"threads": [thread("1", "a@x.com", "promo"), thread("2", "keep@x.com", "bill")]})
        res = self.run_zs("act", "--state", self.state, "--action", "release", "archived=" + f)
        self.assertEqual([a["thread"] for a in res["actions"]], ["1"])
        self.assertEqual(res["actions"][0]["calls"][0], {"tool": "unlabel_thread", "threadId": "1",
                                                         "labelIds": ["Label_Q"]})
        self.run_zs("record", "--state", self.state, self.path("d.json", res))
        self.assertEqual(self.read_state()["plans"], {})
        undo = self.run_zs("undo", "--state", self.state)["calls"]
        self.assertEqual(undo, [{"tool": "label_thread", "threadId": "1", "labelIds": ["Label_Q"]},
                                {"tool": "unlabel_thread", "threadId": "1", "labelIds": ["INBOX"]}])

    def test_act_delete_from_quarantine_undo_keeps_it_out_of_inbox(self):
        f = self.path("q.json", {"threads": [thread("1", "a@x.com", "promo")]})
        res = self.run_zs("act", "--state", self.state, "--action", "delete", "archived=" + f)
        self.run_zs("record", "--state", self.state, self.path("d.json", res))
        self.assertEqual(self.run_zs("undo", "--state", self.state)["calls"],
                         [{"tool": "unlabel_thread", "threadId": "1", "labelIds": ["TRASH"]}])

    def test_sweep_queries_chunk_applied_senders(self):
        for i in range(20):
            self.plan(f"s{i}@x.com", {"default": "archive"})
        self.edit(lambda s: [p.update(status="applied") for p in s["plans"].values()])
        res = self.run_zs("sweep-queries", "--state", self.state, "--since", "2026/12/01")
        self.assertEqual(len(res["queries"]), 2)
        self.assertTrue(res["queries"][0].endswith("after:2026/12/01"))


if __name__ == "__main__":
    unittest.main()
