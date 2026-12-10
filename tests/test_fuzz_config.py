"""Fuzzing configuration: the environment settings that pace the app (COLLECT_EVERY_MIN, RULES_EVERY_MIN,
GMAIL_UNITS_PER_SEC) and PORT, given junk, signs, zero, NaN, infinity, huge numbers and unicode digits.

The app must either start with a value inside the range it can run with, or refuse to start (SystemExit) with a
sentence naming the setting. It used to accept 0 or a negative interval: every() then ran the job in a tight loop
(time.sleep of a negative number raises, which the loop logs to unified.log and then runs again), flooding Gmail,
the AI provider and the database. GMAIL_UNITS_PER_SEC of 0 divided by zero on every Gmail call, and a negative or NaN
one made every call fail on time.sleep.

The other number settings (sizes, caps, tries, waits) get the same start-up check (class Numbers). Before, each was a
bare int()/float() at import: a value that was not a number stopped the app with a traceback, and a value out of
range was taken as it was. Some of those were silently wrong rather than refused:
- SENDER_WAIT=-1 made every action on a busy sender wait forever (a lock timeout of -1 means no timeout), and any
  other negative or NaN value failed every sender action.
- BACKFILL_STEP=0 left the back-fill "not done" forever (it reads 0 messages a run); a negative one, and a negative
  AI_PLANS_PER_RUN, made a negative SQL LIMIT, so every collector or background analyst run failed.
- PREVIEW_MAX=0 counted nothing and reported every step as "0 or more" in the confirm dialog of a destructive action.
- QUARANTINE_SHOW or UNDO_REFRESH below 0 cut the end off their lists instead of limiting them.

Seeded (stdlib random), with a fixed number of values, so every run is the same."""
import glob, json, math, os, random, re, subprocess, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import app, core  # noqa: E402

SEED, ROUNDS = 1409, 400
PIECES = ["", " ", "0", "1", "5", "15", "-", "+", ".", "e", "nan", "inf", "x", "١", "²", "_", "0x10", "\x00",
          "9" * 30]
NAMES = ("COLLECT_EVERY_MIN", "RULES_EVERY_MIN", "PORT", "GMAIL_UNITS_PER_SEC")


class Env(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in NAMES}
        self.addCleanup(self.restore)

    def restore(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_any_value_starts_in_range_or_refuses_by_name(self):
        r, broken = random.Random(SEED), {}
        for _ in range(ROUNDS):
            value = "".join(r.choice(PIECES) for _ in range(r.randint(0, 3)))
            for k in NAMES:
                os.environ[k] = value.replace("\x00", "")   # the environment cannot hold a NUL
            try:
                got = app.settings()
            except SystemExit as e:
                if not any(k in str(e) for k in NAMES):
                    broken.setdefault("refused without naming the setting", value)
                continue
            except Exception as e:  # noqa: BLE001 - what this test looks for
                broken.setdefault(type(e).__name__, value)
                continue
            collect, rules, port, rate = got
            if not (1 <= collect <= 1440 and 1 <= rules <= 1440 and 1 <= port <= 65535):
                broken.setdefault("out of range", (value, got))
            if not (math.isfinite(rate) and rate > 0):
                broken.setdefault("bad rate", (value, got))
        self.assertEqual(broken, {})

    def test_zero_or_a_negative_interval_is_refused(self):
        for bad in ("0", "-1", "-15"):
            os.environ["COLLECT_EVERY_MIN"] = bad
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as e:
                app.settings()
            self.assertIn("COLLECT_EVERY_MIN", str(e.exception))

    def test_defaults_and_good_values_are_kept(self):
        for k in NAMES:
            os.environ.pop(k, None)
        self.assertEqual(app.settings(), (15, 10, 8080, 50.0))
        os.environ.update(COLLECT_EVERY_MIN=" 30 ", RULES_EVERY_MIN="5", PORT="9000", GMAIL_UNITS_PER_SEC="12.5")
        self.assertEqual(app.settings(), (30, 5, 9000, 12.5))

    def test_the_gmail_rate_is_checked_when_it_is_read(self):
        for bad in ("0", "-5", "nan", "inf", "x"):
            os.environ["GMAIL_UNITS_PER_SEC"] = bad
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                core.env_number("GMAIL_UNITS_PER_SEC", 50.0, 0.01, 10000.0, float)


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Each number setting: where the app keeps the value it read (module and attribute), and its range.
# DEFAULT - Roy may change: the ranges. Each keeps the default, and 0 where 0 has a meaning (off, no wait, no tries).
NUMBERS = {
    "PROTECT_TRIES": ("actions", "PROTECT_TRIES", 0, 100, int),
    "QUARANTINE_SHOW": ("actions", "SHOW", 0, 10000, int),
    "PREVIEW_MAX": ("actions", "PREVIEW_MAX", 1, 1000000, int),
    "PREVIEW_LOOKUPS": ("actions", "PREVIEW_LOOKUPS", 0, 10000, int),
    "AI_MAX_CALLS_PER_DAY": ("ai", "DAILY_CAP", 0, 100000, int),
    "AI_PLANS_PER_RUN": ("ai", "PLANS_PER_RUN", 0, 100, int),
    "AI_MIN_EMAILS": ("ai", "MIN_EMAILS", 1, 100000, int),
    "AI_SORT_RETRIES": ("aisort", "SORT_RETRIES", 0, 100, int),
    "BACKFILL_DAYS": ("collector", "BACKFILL_DAYS", 0, 36500, int),
    "BACKFILL_STEP": ("collector", "BACKFILL_STEP", 1, 100000, int),
    "MAX_BULK": ("gmailops", "MAX_BULK", 1, 10000000, int),
    "UNDO_REFRESH": ("gmailops", "UNDO_REFRESH", 0, 100000, int),
    "SENDER_WAIT": ("gmailops", "SENDER_WAIT", 0.0, 3600.0, float),
    "BULK_LOOKUPS": ("gmailops", "BULK_LOOKUPS", 0, 100000, int),
    "RULES_AUTO_MAX_DELETES": ("rulesync", "AUTO_MAX_DELETES", 0, 1000, int),
    "DB_POOL_SIZE": ("core", "POOL_DB.size", 1, 1000, int),
}
# Run in a child process: it imports the module that reads a setting again for every value (with only that setting
# changed), and reports what the module kept or the sentence the app stopped with.
CHILD = r"""
import importlib, json, os, sys
sys.path.insert(0, os.getcwd())
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")
import app  # noqa: F401 - everything imported once, as at start
out = []
for name, value, mod, attr in json.load(sys.stdin):
    os.environ.pop(name, None)
    if value is not None:
        os.environ[name] = value
    sys.modules.pop(mod, None)
    try:
        got = importlib.import_module(mod)
        for part in attr.split("."):
            got = getattr(got, part)
        out.append(["ok", got])
    except SystemExit as e:
        out.append(["exit", str(e)])
    except BaseException as e:  # noqa: BLE001 - reported to the test
        out.append(["crash", type(e).__name__ + ": " + str(e)])
    os.environ.pop(name, None)
print(json.dumps(out))
"""


def read_settings(cases):
    """[(setting, value or None for unset)] -> [("ok", value kept) | ("exit", message) | ("crash", error)]"""
    payload = json.dumps([[n, v, *NUMBERS[n][:2]] for n, v in cases])
    env = {k: v for k, v in os.environ.items() if k not in NUMBERS}
    r = subprocess.run([sys.executable, "-c", CHILD], cwd=ROOT, input=payload, capture_output=True, text=True,
                       timeout=300, env=env)
    if r.returncode:
        raise AssertionError(r.stderr[-2000:])
    return [tuple(x) for x in json.loads(r.stdout)]


class Numbers(unittest.TestCase):
    def test_no_number_setting_is_read_without_its_range(self):
        bare = []
        for path in glob.glob(os.path.join(ROOT, "*.py")):
            with open(path, encoding="utf-8") as f:
                bare += re.findall(r'(?:int|float)\(os\.environ\.get\(\s*"([A-Z_]+)"', f.read())
        self.assertEqual(bare, [], "read these with core.env_number and a range")

    def test_any_value_is_kept_in_range_or_refused_by_name(self):
        r = random.Random(SEED + 1)
        cases = []
        for name, (_, _, low, high, kind) in NUMBERS.items():
            edges = [None, str(low), str(high), "-1", "nan", "inf", "x", "9" * 30, str(high + 1)]
            edges += [str(low - 1) if kind is int else str(low - 0.5), "1.5" if kind is int else "1e400"]
            cases += [(name, v) for v in edges]
            cases += [(name, "".join(r.choice(PIECES) for _ in range(r.randint(1, 3))).replace("\x00", ""))
                      for _ in range(12)]
        broken = {}
        for (name, value), (how, got) in zip(cases, read_settings(cases)):
            low, high, kind = NUMBERS[name][2:]
            if how == "exit":
                if name not in got:
                    broken.setdefault("refused without naming the setting", (name, value, got))
            elif how != "ok":
                broken.setdefault(how, (name, value, got))
            elif not (isinstance(got, (int, float)) and math.isfinite(got) and low <= got <= high):
                broken.setdefault("kept out of range", (name, value, got))
        self.assertEqual(broken, {})

    def test_hazards_are_refused_and_defaults_kept(self):
        bad = [("SENDER_WAIT", "-1"), ("SENDER_WAIT", "nan"), ("BACKFILL_STEP", "0"), ("BACKFILL_STEP", "-5"),
               ("AI_PLANS_PER_RUN", "-1"), ("PREVIEW_MAX", "0"), ("QUARANTINE_SHOW", "-3"), ("UNDO_REFRESH", "-1"),
               ("MAX_BULK", "abc"), ("DB_POOL_SIZE", "0")]
        for (name, value), (how, got) in zip(bad, read_settings(bad)):
            with self.subTest(name=name, value=value):
                self.assertEqual(how, "exit", got)
                self.assertIn(name, got)
        defaults = {"PROTECT_TRIES": 8, "QUARANTINE_SHOW": 600, "PREVIEW_MAX": 20000, "PREVIEW_LOOKUPS": 100,
                    "AI_MAX_CALLS_PER_DAY": 400, "AI_PLANS_PER_RUN": 4, "AI_MIN_EMAILS": 5, "AI_SORT_RETRIES": 5,
                    "BACKFILL_DAYS": 0, "BACKFILL_STEP": 2000, "MAX_BULK": 200000, "UNDO_REFRESH": 500,
                    "SENDER_WAIT": 30.0, "BULK_LOOKUPS": 300, "RULES_AUTO_MAX_DELETES": 3, "DB_POOL_SIZE": 10}
        self.assertEqual(set(defaults), set(NUMBERS))
        unset = read_settings([(n, None) for n in defaults])
        self.assertEqual(dict(zip(defaults, unset)), {n: ("ok", v) for n, v in defaults.items()})
        good = read_settings([("SENDER_WAIT", "0"), ("PROTECT_TRIES", " 12 "), ("BACKFILL_DAYS", "365")])
        self.assertEqual(good, [("ok", 0.0), ("ok", 12), ("ok", 365)])


if __name__ == "__main__":
    unittest.main()
