"""Static checks with the settings in pyproject.toml: ruff (pyflakes when ruff is not installed) and mypy on the app's
modules and tests/fakes.py; ESLint (eslint.config.mjs, core rules only) on app.js and the page tests. Each is skipped
when its tool is not installed, like the node page tests; `pip install ruff mypy`, `npm install -g eslint`."""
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

    @unittest.skipUnless(shutil.which("mypy"), "mypy not installed")
    def test_mypy_finds_nothing(self):
        # the files and options are in pyproject.toml; this interpreter's packages (psycopg, cryptography) are used
        r = run(["mypy", "--python-executable", sys.executable], timeout=600)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_strict_modules_stay_strict(self):
        # the modules checked with every function annotated; one may be added, none dropped
        import tomllib
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            conf = tomllib.load(f)["tool"]["mypy"]
        strict = {m for o in conf["overrides"] if o.get("disallow_untyped_defs") for m in o["module"]}
        self.assertLessEqual({"access", "actions", "app", "core", "gmailops", "izdb", "rulesync", "guard", "analytics",
                              "cleanup", "collector", "aisort", "check_upstream", "inbox", "ai", "fakes"}, strict)

    @unittest.skipUnless(shutil.which("eslint"), "eslint not installed")
    def test_eslint_finds_nothing(self):
        r = run(["eslint", "app.js", "tests"])   # the rules are in eslint.config.mjs
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
