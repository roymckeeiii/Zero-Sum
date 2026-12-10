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

    STRICT = ("disallow_untyped_defs", "disallow_incomplete_defs", "disallow_any_generics", "warn_return_any")

    def test_strict_modules_stay_strict(self):
        # the modules checked with every function annotated; one may be added, none dropped. A module counts only when
        # it is in `files` (or it is not checked at all) and every strict option is on for it once overrides apply.
        import tomllib
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            conf = tomllib.load(f)["tool"]["mypy"]
        checked = {os.path.splitext(os.path.basename(p))[0] for p in conf["files"]}

        def effective(module, option):
            value = conf.get(option, False)
            for o in conf.get("overrides", []):
                if module in o["module"] and option in o:
                    value = o[option]
            return value

        strict = {m for m in checked if all(effective(m, opt) is True for opt in self.STRICT)}
        self.assertLessEqual({"access", "actions", "app", "core", "gmailops", "izdb", "rulesync", "guard", "analytics",
                              "cleanup", "collector", "aisort", "check_upstream", "inbox", "ai", "fakes"}, strict)

    def test_strict_options_are_set_once_for_every_checked_file(self):
        # set in [tool.mypy] itself, so a file added to `files` is strict without a second module list to keep in step,
        # and no override turns one of them off again
        import tomllib
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            conf = tomllib.load(f)["tool"]["mypy"]
        self.assertEqual({opt: conf.get(opt) for opt in self.STRICT}, {opt: True for opt in self.STRICT})
        relaxed = [(o["module"], opt) for o in conf.get("overrides", []) for opt in self.STRICT if opt in o]
        self.assertEqual(relaxed, [])

    def test_test_files_close_what_they_open_and_run_whole_on_their_own(self):
        # open(...).read() leaves the file to the garbage collector (a ResourceWarning per file), and a
        # `if __name__ == "__main__"` block above other classes runs the file directly without them
        import ast
        bad = []
        for path in sorted(glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "tests", "*.py"))
                           + glob.glob(os.path.join(ROOT, "tools", "*.py"))):
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            name = os.path.relpath(path, ROOT)
            for n in ast.walk(tree):
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Call)
                        and getattr(n.func.value.func, "id", None) == "open"):
                    bad.append(f"{name}:{n.lineno} open(...).{n.func.attr}() without closing")
            mains = [i for i, n in enumerate(tree.body) if isinstance(n, ast.If) and "__main__" in ast.unparse(n.test)]
            if mains and mains[-1] != len(tree.body) - 1:
                bad.append(f"{name}:{tree.body[mains[-1]].lineno} __main__ block is not at the end")
        self.assertEqual(bad, [])

    @unittest.skipUnless(shutil.which("eslint"), "eslint not installed")
    def test_eslint_finds_nothing(self):
        r = run(["eslint", "app.js", "tests"])   # the rules are in eslint.config.mjs
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
