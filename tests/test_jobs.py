"""The scheduled-job plumbing in app.py (every, auto_rules) and core's log/setting helpers they lean on."""
import contextlib, io, os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import app, core  # noqa: E402
from fakes import Db, Patched  # noqa: E402


class Stop(BaseException):
    """Ends the job loop in a test (a BaseException, so the loop's own `except Exception` does not catch it)."""


class Every(unittest.TestCase):
    def run_loop(self, fn, rounds):
        sleeps, logged = [], []

        def sleep(s):
            sleeps.append(s)
            if len(sleeps) > rounds:
                raise Stop()

        class Thread:   # runs the loop here, at once
            def __init__(self, target, daemon=None):
                self.target, self.daemon = target, daemon

            def start(self):
                with contextlib.suppress(Stop):
                    self.target()
        with Patched(app.time, sleep=sleep), Patched(app.threading, Thread=Thread), \
                Patched(app, log=lambda kind, msg, account=None: logged.append((kind, msg))):
            app.every(900, fn, 20)
        return sleeps, logged

    def test_a_job_that_fails_is_logged_and_runs_again_next_time(self):
        calls = []

        def collect_all():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database down")
        sleeps, logged = self.run_loop(collect_all, rounds=2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps[:3], [20, 900, 900])   # first delay, then the interval after each run, failed or not
        self.assertEqual(logged, [("job-error", "collect_all: database down")])

    def test_a_long_error_is_cut_short_in_the_log(self):
        def job():
            raise RuntimeError("x" * 2000)
        _, logged = self.run_loop(job, rounds=1)
        self.assertEqual(len(logged[0][1]), 500)


class AutoRules(unittest.TestCase):
    def test_nothing_happens_while_auto_sync_is_off(self):
        synced = []
        with Patched(core, setting=lambda k, d=None: "0"), \
                Patched(app.rulesync, sync=lambda **k: synced.append(k) or {"ops": []}):
            app.auto_rules()
        self.assertEqual(synced, [])

    def test_when_on_it_applies_an_automatic_sync_and_reports_changes_and_held_deletes(self):
        synced, out = [], io.StringIO()
        ops = [{"op": "same"}, {"op": "create"}, {"op": "update"}, {"op": "held"}]
        with Patched(core, setting=lambda k, d=None: "1" if k == "rules_auto" else d), \
                Patched(app.rulesync, sync=lambda **k: synced.append(k) or {"ops": ops}), contextlib.redirect_stdout(out):
            app.auto_rules()
        self.assertEqual(synced, [{"apply": True, "auto": True}])
        self.assertIn("2 change(s), 1 waiting for Sync now", out.getvalue())

    def test_a_quiet_sync_prints_nothing(self):
        out = io.StringIO()
        with Patched(core, setting=lambda k, d=None: "1"), \
                Patched(app.rulesync, sync=lambda **k: {"ops": [{"op": "same"}]}), contextlib.redirect_stdout(out):
            app.auto_rules()
        self.assertEqual(out.getvalue(), "")


class CollectNow(unittest.TestCase):
    """POST /api/collect ("Collect now" on the Cleanup tab)."""

    def setUp(self):
        self.started = []

        class Thread:
            def __init__(s, target, daemon=None):
                s.target = target

            def start(s):
                self.started.append(s.target)
        p = Patched(app.threading, Thread=Thread)
        p.__enter__()
        self.addCleanup(p.__exit__)

    def test_it_starts_a_run_in_the_background(self):
        self.assertEqual(app._collect({}), {"ok": True, "started": True})
        self.assertEqual(self.started, [app.collector.collect_all])

    def test_while_a_run_is_going_it_says_so_and_starts_nothing(self):
        app.collector.COLLECT_LOCK.acquire()
        try:
            self.assertEqual(app._collect({}), {"ok": True, "started": False, "running": True})
        finally:
            app.collector.COLLECT_LOCK.release()
        self.assertEqual(self.started, [])


class LogAndSettings(unittest.TestCase):
    def test_log_writes_the_line_and_prunes_old_ones(self):
        db, out = Db(), io.StringIO()
        with Patched(core, db=db), contextlib.redirect_stdout(out):
            core.log("collect-error", "y" * 3000, "me@x.com")
        (_sql, params), = db.said("INSERT INTO unified.log")
        self.assertEqual(params[:2], ("collect-error", "me@x.com"))
        self.assertEqual(len(params[2]), 2000)
        self.assertTrue(db.said("DELETE FROM unified.log"))
        self.assertTrue(out.getvalue().startswith("[collect-error] me@x.com "))

    def test_log_never_breaks_its_caller_when_the_database_is_down(self):
        class Down:
            def __enter__(self):
                raise OSError("connection refused")

            def __exit__(self, *a):
                return False
        with Patched(core, db=Down), contextlib.redirect_stdout(io.StringIO()) as out:
            core.log("job-error", "boom")   # no exception
        self.assertIn("[job-error] - boom", out.getvalue())

    def test_settings_round_trip_through_one_upsert(self):
        db = Db()
        with Patched(core, db=db):
            core.set_setting("rules_auto", 1)
            (sql, params), = db.said("INSERT INTO unified.settings")
            self.assertIn("ON CONFLICT (k) DO UPDATE", sql)
            self.assertEqual(params, ("rules_auto", "1"))   # stored as text
            self.assertEqual(core.setting("missing", "dflt"), "dflt")
            db.on("SELECT v FROM unified.settings", [("1",)])
            self.assertEqual(core.setting("rules_auto"), "1")


if __name__ == "__main__":
    unittest.main()
