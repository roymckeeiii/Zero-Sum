"""The shared fakes (tests/fakes.py) stand in for core.gmail, core.Accounts and a psycopg connection. If one of them
drifts from the real thing (a parameter renamed or added, another exception), the tests that use it keep passing while
the code they test would fail in production. These checks hold the fakes to the real signatures and behaviour."""
import inspect, os, sys, time, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import psycopg  # noqa: E402

import core  # noqa: E402
import fakes  # noqa: E402


def params(fn, skip_self=True):
    """(name, default) for each parameter, `self` left out."""
    ps = list(inspect.signature(fn).parameters.values())
    return [(p.name, p.default) for p in (ps[1:] if skip_self else ps)]


class Signatures(unittest.TestCase):
    def test_the_gmail_fake_takes_what_core_gmail_takes(self):
        self.assertEqual(params(fakes.Gmail.__call__), params(core.gmail, skip_self=False))

    def test_every_accounts_method_the_fake_has_matches_core_accounts(self):
        mine = [n for n, v in vars(fakes.Accounts).items() if callable(v) and not n.startswith("_")]
        self.assertEqual(sorted(mine), ["email", "list", "master", "row"])
        for n in mine:
            with self.subTest(method=n):
                self.assertEqual(params(getattr(fakes.Accounts, n)), params(getattr(core.Accounts, n)))

    def test_the_db_fake_is_called_like_a_psycopg_connection_and_cursor(self):
        for real, fake in ((psycopg.Connection.execute, fakes.Db.execute), (psycopg.Cursor.execute, fakes.Db.execute),
                           (psycopg.Cursor.executemany, fakes.Db.executemany)):
            with self.subTest(real=real.__qualname__):
                want = [(p.name, p.default) for p in list(inspect.signature(real).parameters.values())[1:3]]
                got = params(fake)
                self.assertEqual(len(got), 2)      # the two positional parameters the app passes
                self.assertEqual(got[1][1], want[1][1])   # and the second's default (None, or required)
        for name in ("fetchall", "fetchone"):
            self.assertTrue(hasattr(psycopg.Cursor, name) and hasattr(fakes.Result, name))
        for name in ("cursor", "commit", "execute"):
            self.assertTrue(hasattr(psycopg.Connection, name) and hasattr(fakes.Db, name))


class Behaviour(unittest.TestCase):
    def test_an_unknown_account_is_a_key_error_in_both(self):
        # app.py answers a KeyError with 400 (a bad request) and anything else with 502; inbox.action() and the sender
        # actions look the account up first, so a fake that raised something else would test the wrong answer
        real = core.Accounts()
        real.rows, real.at = [{"id": "acc1", "email": "a@x.com", "name": "a"}], time.time()
        fake = fakes.Accounts("a@x.com")
        for accs in (real, fake):
            with self.subTest(accounts=type(accs).__module__):
                self.assertEqual(accs.email("acc1"), "a@x.com")
                with self.assertRaises(KeyError):
                    accs.row("acc9")
                with self.assertRaises(KeyError):
                    accs.email("acc9")

    def test_gmail_fake_errors_read_like_core_gmail_errors(self):
        # the callers log str(e) and tell a missing filter or message from other failures by the status in it
        self.assertTrue(issubclass(core.GmailError, RuntimeError))
        g = fakes.Gmail()
        with self.assertRaisesRegex(RuntimeError, r"^Gmail DELETE /settings/filters/F9: 404 "):
            g("acc1", "/settings/filters/F9", "DELETE")
        with self.assertRaisesRegex(RuntimeError, r"^Gmail GET /messages/aa11: 404 "):
            g("acc1", "/messages/aa11?format=metadata")


if __name__ == "__main__":
    unittest.main()
