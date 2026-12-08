"""Fuzzing configuration: the environment settings that pace the app (COLLECT_EVERY_MIN, RULES_EVERY_MIN,
GMAIL_UNITS_PER_SEC) and PORT, given junk, signs, zero, NaN, infinity, huge numbers and unicode digits.

The app must either start with a value inside the range it can run with, or refuse to start (SystemExit) with a
sentence naming the setting. It used to accept 0 or a negative interval: every() then ran the job in a tight loop
(time.sleep of a negative number raises, which the loop logs to unified.log and then runs again), flooding Gmail,
the AI provider and the database. GMAIL_UNITS_PER_SEC of 0 divided by zero on every Gmail call, and a negative or NaN
one made every call fail on time.sleep.

Seeded (stdlib random), with a fixed number of values, so every run is the same."""
import math, os, random, sys, unittest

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


if __name__ == "__main__":
    unittest.main()
