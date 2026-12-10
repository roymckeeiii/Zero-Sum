"""The Inbox tab's reads: one message opened in the reader, the account list with unread counts, and which Inbox Zero
rules ran on the listed messages. No network or DB."""
import base64, os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("EMAIL_ENCRYPT_SECRET", "test-secret")
os.environ.setdefault("EMAIL_ENCRYPT_SALT", "test-salt")

import inbox  # noqa: E402
from fakes import Accounts, Db, Patched  # noqa: E402


def part(mime, text):
    return {"mimeType": mime, "body": {"data": base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")}}


class Reader(unittest.TestCase):
    def setUp(self):
        self.reads = []
        msg = {"id": "abc123", "threadId": "t1", "payload": {
            "mimeType": "multipart/alternative",
            "headers": [{"name": "From", "value": "Shop <deals@shop.com>"}, {"name": "Subject", "value": "Hi"},
                        {"name": "To", "value": "me@x.com"}, {"name": "Date", "value": "Mon, 1 Dec 2026"}],
            "parts": [part("text/plain", "plain é"), {"mimeType": "multipart/related",
                                                      "parts": [part("text/html", "<p>rich é</p>")]}]}}
        p = Patched(inbox, ACC=Accounts("me@x.com", "two@x.com"),
                    gmail=lambda acc, path, *a, **k: self.reads.append((acc, path)) or msg)
        p.__enter__()
        self.addCleanup(p.__exit__)

    def test_a_message_opens_with_its_html_body_and_headers(self):
        m = inbox.message({"account": ["acc2"], "id": ["abc123"]})
        self.assertEqual(self.reads, [("acc2", "/messages/abc123?format=full")])
        self.assertEqual((m["kind"], m["body"]), ("html", "<p>rich é</p>"))   # the html part, however deep it sits
        self.assertEqual((m["from"], m["subject"], m["to"], m["cc"], m["email"]),
                         ("Shop <deals@shop.com>", "Hi", "me@x.com", "", "two@x.com"))

    def test_plain_text_when_there_is_no_html(self):
        self.assertEqual(inbox.body_of(part("text/plain", "only text")), ("text", "only text"))
        self.assertEqual(inbox.body_of({"mimeType": "multipart/mixed", "parts": None}), ("text", ""))

    def test_an_id_not_of_gmails_shape_never_reaches_the_api_path(self):
        for bad in ("../../settings/filters", "abc123?format=raw", "ABC123", "abc", "abc123/trash", ""):
            with self.assertRaises(ValueError, msg=bad):
                inbox.message({"account": ["acc1"], "id": [bad]})
        self.assertEqual(self.reads, [])


class AccountList(unittest.TestCase):
    def test_an_account_gmail_refuses_is_listed_with_its_error_not_dropped(self):
        def gmail(acc, path, *a, **k):
            if acc == "acc1":
                raise PermissionError("no usable Google login for me@x.com: re-link it in Inbox Zero")
            return {"threadsUnread": 4}
        with Patched(inbox, ACC=Accounts("me@x.com", "two@x.com"), gmail=gmail):
            got = {a["email"]: a for a in inbox.accounts()}
        self.assertEqual((got["two@x.com"]["unread"], got["two@x.com"]["ok"]), (4, True))
        self.assertEqual((got["me@x.com"]["unread"], got["me@x.com"]["ok"]), (0, False))
        self.assertIn("re-link", got["me@x.com"]["error"])


class RulesRun(unittest.TestCase):
    def test_rules_are_looked_up_per_account_and_unnamed_ones_left_out(self):
        db = Db().on('FROM "ExecutedRule"', lambda p: {
            "acc1": [("m1", "Newsletters", "APPLIED"), ("m1", None, "APPLIED"), ("m2", "Receipts", "SKIPPED")],
            "acc2": [("m1", "Other account", "APPLIED")]}[p[0]])
        items = [{"account": "acc1", "id": "m1"}, {"account": "acc1", "id": "m2"}, {"account": "acc2", "id": "m1"}]
        with Patched(inbox, db=db):
            got = inbox.rules_for(items)
            self.assertEqual(inbox.rules_for([]), {})
        self.assertEqual(got, {("acc1", "m1"): [{"name": "Newsletters", "status": "APPLIED"}],
                               ("acc1", "m2"): [{"name": "Receipts", "status": "SKIPPED"}],
                               ("acc2", "m1"): [{"name": "Other account", "status": "APPLIED"}]})
        self.assertEqual([p for _, p in db.sql], [("acc1", ["m1", "m2"]), ("acc2", ["m1"])])   # none for no items


if __name__ == "__main__":
    unittest.main()
