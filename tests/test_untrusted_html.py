"""Untrusted text drawn into the page (tests/untrusted_html.js): subjects, previews, AI verdicts and stored plans stay
text, and the email frame turns DNS prefetch off."""
import os, shutil, subprocess, unittest

HERE = os.path.dirname(os.path.abspath(__file__))


@unittest.skipUnless(shutil.which("node"), "node not installed")
class UntrustedHtml(unittest.TestCase):
    def test_untrusted_text_stays_text_and_the_frame_does_not_prefetch(self):
        r = subprocess.run(["node", os.path.join(HERE, "untrusted_html.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("UNTRUSTED OK", r.stdout)


if __name__ == "__main__":
    unittest.main()
