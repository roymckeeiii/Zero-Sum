"""Fuzzing what the AI provider answers, through a fake provider (urlopen stand-in; nothing leaves the machine): the raw
HTTP body (not JSON, not UTF-8, cut short), the envelope ({"choices": [{"message": {"content": ...}}]} with parts
missing or of the wrong type) and the JSON the model writes inside it (wrong types, huge and odd numbers, unicode,
nesting). The answer is untrusted, so:

- suggest, make_plan and classify either return something of the documented shape, or fail with RuntimeError (the
  provider gave no usable answer; AITransient after retries) or ValueError (classify: no exact verdict per email);
- never another exception, and never a ValueError for a bad provider body: in a request that reads as a 400 "your
  request was wrong", and it was not.

Seeded (stdlib random), with a fixed number of answers, so every run is the same."""
import io, json, os, random, re, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import ai, guard  # noqa: E402
from fakes import Accounts, Db, Patched  # noqa: E402

SEED, ROUNDS = 1406, 400
ATOMS = [None, True, False, 0, 1, 2, 3, -1, 2 ** 70, 1.5, float("nan"), float("inf"), "", " ", "1", "2", " 3 ", "\u00b2",
         "\u0661", "order", "keep", "archive", "quarantine", "delete", "block", "spam", "protect", "ai", "words",
         "x" * 2000, "\u202e\x00\U0001F4E6", "Orders", "{", "}", "```"]
KEYS = ["action", "keep_words", "reason", "mode", "groups", "default", "keep_rule", "label", "words", "keep", "drop"]


class Fuzz:
    def __init__(self, seed):
        self.r = random.Random(seed)

    def value(self, depth=0):
        x = self.r.random()
        if depth < 3 and x < 0.25:
            return [self.value(depth + 1) for _ in range(self.r.randint(0, 4))]
        if depth < 3 and x < 0.4:
            return self.obj(depth + 1)
        return self.r.choice(ATOMS)

    def obj(self, depth=0):
        return {self.r.choice(KEYS): self.value(depth) for _ in range(self.r.randint(0, 6))}

    def content(self):
        """What the model writes: JSON (maybe wrapped in prose or a code fence, maybe cut short), or not JSON at all."""
        text = json.dumps(self.obj() if self.r.random() < 0.85 else self.value())
        x = self.r.random()
        if x < 0.2:
            text = f"Sure! ```json\n{text}\n``` hope that helps {{"
        elif x < 0.3:
            text = text[:self.r.randint(0, len(text))]
        elif x < 0.35:
            return self.value()   # not text at all
        return text

    def body(self):
        """The HTTP body the provider sends back."""
        x = self.r.random()
        if x < 0.06:
            return self.r.choice([b"", b"<html>502 Bad Gateway</html>", b"\xff\xfe\x00{", b'{"choices": [', b"null"])
        if x < 0.15:
            return json.dumps(self.value()).encode()
        if x < 0.25:
            env = {"choices": self.value()}
        elif x < 0.32:
            env = {"choices": [self.value()]}
        elif x < 0.4:
            env = {"choices": [{"message": self.value()}]}
        else:
            env = {"choices": [{"message": {"content": self.content()}}]}
        return json.dumps(env).encode()


class Answers(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.db, self.bodies = Db(), []
        self.db.on("INSERT INTO unified.settings", [(1,)])
        self.db.on("SELECT subject FROM unified.msg", [("Your order shipped",), ("SALE ends tonight",)])

        def urlopen(req, timeout=None):
            return io.BytesIO(self.bodies.pop(0))
        for mod, names in ((ai, dict(db=self.db, KEY="k", _sleep=lambda s: None, ACC=Accounts("me@x.com"))),
                           (ai.urllib.request, dict(urlopen=urlopen))):
            p = Patched(mod, **names)
            p.__enter__()
            self.addCleanup(p.__exit__)

    def check_suggestion(self, out):
        self.assertIn(out["action"], ai.ACTIONS)
        self.assertIsInstance(out["keep_words"], list)
        self.assertLessEqual(len(out["keep_words"]), 6)
        for w in out["keep_words"]:
            self.assertIsInstance(w, str)
            self.assertTrue(0 < len(w) <= ai.AI_WORD_MAX and w == w.strip(), w)
            if len(w) > 40:   # kept whole, not cut mid-word: Apply refuses it until it is shortened
                with self.assertRaises(ValueError):
                    guard.keep_query([w])
        if out["action"] in ("keep", "protect"):
            self.assertEqual(out["keep_words"], [])
        self.assertIsInstance(out["reason"], str)
        self.assertLessEqual(len(out["reason"]), 300)

    def check_plan(self, out):
        self.assertIn(out["mode"], ("words", "ai"))
        self.assertIn(out["default"], ai.GROUP_ACTIONS)
        self.assertIsInstance(out["keep_rule"], str)
        if out["mode"] == "ai":
            self.assertTrue(out["keep_rule"])
        self.assertLessEqual(len(out["groups"]), 4)
        for g in out["groups"]:
            self.assertEqual(set(g), {"label", "words", "action"})
            self.assertIn(g["action"], ai.GROUP_ACTIONS)
            self.assertIsInstance(g["label"], str)
            self.assertLessEqual(len(g["label"]), 40)
            self.assertTrue(g["words"])
            self.assertTrue(all(isinstance(w, str) and 0 < len(w) <= ai.AI_WORD_MAX for w in g["words"]), g["words"])
        self.assertIsInstance(out["reason"], str)

    def run_one(self, call, check, body, broken):
        self.bodies[:] = [body] * ai.AI_TRIES
        try:
            out = call()
        except ai.AILimit:
            raise
        except RuntimeError:
            return
        except ValueError as e:
            if call.__name__ != "classify_call":
                broken.setdefault(("ValueError", call.__name__, str(e)[:60]), body[:300])
            return
        except Exception as e:  # noqa: BLE001 - what this test looks for
            broken.setdefault((type(e).__name__, call.__name__, str(e)[:60]), body[:300])
            return
        try:
            check(out)
        except AssertionError as e:
            broken.setdefault(("bad shape", call.__name__, str(e)[:80]), body[:300])

    def test_any_provider_answer_gives_a_valid_result_or_a_provider_error(self):
        def suggest_call():
            return ai.suggest({"addr": "deals@shop.com"})

        def plan_call():
            return ai.make_plan("deals@shop.com")

        def classify_call():
            return ai.classify("keep orders", [("a", "b"), ("c", "d"), ("e", "f")])

        def verdicts(out):
            self.assertEqual(len(out), 3)
            self.assertTrue(all(isinstance(v, bool) for v in out))
        fuzz, broken = Fuzz(SEED), {}
        for call, check in ((suggest_call, self.check_suggestion), (plan_call, self.check_plan),
                            (classify_call, verdicts)):
            for _ in range(ROUNDS):
                self.run_one(call, check, fuzz.body(), broken)
        self.assertEqual(broken, {})

    def answer(self, content):
        return json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    def test_a_body_that_is_not_json_is_a_provider_error_not_a_bad_request(self):
        for body in (b"<html>502 Bad Gateway</html>", b"", b"\xff\xfe\x00{"):
            with self.subTest(body=body):
                self.bodies[:] = [body]
                with self.assertRaises(RuntimeError):
                    ai.classify("keep orders", [("a", "b")])

    def test_content_that_is_not_text_is_a_provider_error(self):
        for content in (["{}"], {"keep": [1]}, 5):
            with self.subTest(content=content):
                self.bodies[:] = [self.answer(content)]
                with self.assertRaises(RuntimeError):
                    ai.classify("keep orders", [("a", "b")])

    def test_one_keep_word_given_as_text_stays_one_word(self):
        # read letter by letter it became o, r, d, e, r: none of them the word the model meant
        self.bodies[:] = [self.answer('{"action": "delete", "keep_words": "order", "reason": "x"}')]
        self.assertEqual(ai.suggest({"addr": "deals@shop.com"})["keep_words"], ["order"])
        self.bodies[:] = [self.answer('{"groups": [{"label": "O", "words": "order", "action": "keep"}], '
                                      '"default": "quarantine"}')]
        self.assertEqual(ai.make_plan("deals@shop.com")["groups"][0]["words"], ["order"])

    def test_groups_that_are_not_objects_are_left_out(self):
        self.bodies[:] = [self.answer('{"groups": ["order", 5, null, {"words": ["receipt"], "action": "keep"}], '
                                      '"default": "delete"}')]
        plan = ai.make_plan("deals@shop.com")
        self.assertEqual([g["words"] for g in plan["groups"]], [["receipt"]])

    def test_a_keep_rule_that_is_not_text_is_no_rule(self):
        # str() of it would be sent to the AI as the person's rule for every email of this sender
        self.bodies[:] = [self.answer('{"mode": "ai", "keep_rule": {"keep": "orders"}, "default": "delete"}')]
        plan = ai.make_plan("deals@shop.com")
        self.assertEqual((plan["mode"], plan["keep_rule"]), ("words", ""))

    def test_a_plan_is_text_postgres_jsonb_accepts(self):
        # jsonb refuses \u0000 and lone surrogates: the plan could never be saved, and the background analyst would
        # pick the same sender (and spend an AI call on it) every run
        self.bodies[:] = [self.answer('{"mode": "ai", "keep_rule": "keep \\u0000orders\\ud800", "default": "delete", '
                                      '"reason": "r\\u0000", "groups": [{"label": "L\\u0000", "words": ["w"], "action": "keep"}]}')]
        plan = ai.make_plan("deals@shop.com")
        saved = json.dumps(plan)
        self.assertNotIn("\\u0000", saved)
        self.assertNotRegex(saved, r"\\ud[89ab]")
        self.assertEqual(plan["keep_rule"], "keep orders\ufffd")
        self.assertEqual(ai.clean_rule("a\x00b"), "ab")

    def test_a_verdict_number_that_is_not_a_plain_digit_is_refused_cleanly(self):
        self.bodies[:] = [self.answer('{"keep": ["\u00b2"], "drop": []}')]
        with self.assertRaises(ValueError) as e:
            ai.classify("keep orders", [("a", "b")])
        self.assertIn("nothing was changed", str(e.exception))
        self.assertFalse(re.search(r"invalid literal", str(e.exception)))


if __name__ == "__main__":
    unittest.main()
