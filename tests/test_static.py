"""Static checks: ruff with the rules in pyproject.toml (pyflakes when ruff is not installed). Skipped when neither is
installed, like the node page tests; install with `pip install ruff`."""
import glob, importlib.util, os, shutil, subprocess, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(cmd, timeout=180):
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)


class Lint(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ruff"), "ruff not installed")
    def test_ruff_finds_nothing(self):
        r = run(["ruff", "check", "--no-cache", "--output-format", "concise", "."])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipIf(shutil.which("ruff") or not importlib.util.find_spec("pyflakes"), "ruff runs instead, or no pyflakes")
    def test_pyflakes_finds_nothing(self):
        files = sorted(glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "tests", "*.py"))
                       + glob.glob(os.path.join(ROOT, "tools", "*.py")))
        r = run([sys.executable, "-m", "pyflakes", *files])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
