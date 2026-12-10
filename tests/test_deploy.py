"""The deploy definition lives with the app: deploy/env.contract lists exactly the environment variables the code
reads, and deploy/zero-sum.container.in is a hardened quadlet with a health check on the deep endpoint."""
import glob, os, re, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def contract():
    rows = [ln.split(None, 2) for ln in read("deploy", "env.contract").splitlines() if ln.strip() and not ln.startswith("#")]
    return {r[0]: r[1] for r in rows}


class EnvContract(unittest.TestCase):
    def test_it_lists_exactly_the_variables_the_code_reads(self):
        used = set()
        for path in glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "tools", "*.py")):
            used |= set(re.findall(r'(?:os\.environ(?:\.get\(|\[)|env_number\()\s*"([A-Z][A-Z0-9_]*)"', read(path)))
        self.assertEqual(used, set(contract()))

    def test_kinds_are_known_and_sign_in_and_secrets_are_required(self):
        c = contract()
        self.assertLessEqual(set(c.values()), {"required", "optional", "tool"})
        for name in ("DATABASE_URL", "EMAIL_ENCRYPT_SECRET", "EMAIL_ENCRYPT_SALT", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
                     "ALLOWED_EMAILS", "CF_ACCESS_TEAM_DOMAIN", "CF_ACCESS_AUD"):
            self.assertEqual(c[name], "required", name)
        self.assertEqual(c["ALLOW_HEADER_TRUST"], "optional")

    def test_every_variable_is_in_the_readme_configuration_table(self):
        rows = "\n".join(ln for ln in read("README.md").splitlines() if ln.startswith("| `"))
        for name in contract():
            self.assertIn(f"`{name}`", rows, name)

    def test_every_setting_a_user_can_change_is_in_the_example_file(self):
        example = read(".env.example")
        for name, kind in contract().items():
            if kind != "tool" or name == "ADMIN_DATABASE_URL":
                if name in ("AI_BASE_URL", "QUARANTINE_SHOW"):   # documented in README only
                    continue
                self.assertRegex(example, rf"(?m)^#? ?{name}=", name)


class SetupSteps(unittest.TestCase):
    """The set-up steps (README Quick start and Install, the compose file's header) name every required variable the
    user has to fill in: without CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD the `up -d` they end with refuses to start.
    The secrets shared with Inbox Zero come from its own env file, so they are not the user's to fill in."""
    SHARED = {"EMAIL_ENCRYPT_SECRET", "EMAIL_ENCRYPT_SALT", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"}

    def section(self, heading):
        text = read("README.md")
        return text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]

    def test_each_set_up_step_names_the_variables_to_fill_in(self):
        need = {n for n, kind in contract().items() if kind == "required"} - self.SHARED
        self.assertIn("CF_ACCESS_AUD", need)
        compose = "\n".join(ln for ln in read("compose.zero-sum.yml").splitlines() if ln.startswith("#"))
        for where, text in (("Quick start", self.section("Quick start")), ("Install", self.section("Install (Docker Compose)")),
                            ("compose.zero-sum.yml", compose)):
            for name in sorted(need):
                self.assertIn(name, text, f"{where} does not name {name}")


class ConfigurationTable(unittest.TestCase):
    """Every number setting's default and range in the README table and in .env.example are the ones the code uses."""

    @staticmethod
    def shown(v):
        return str(int(v)) if float(v).is_integer() else str(v)

    def settings(self):
        import ast
        out = set()
        for path in glob.glob(os.path.join(ROOT, "*.py")):
            for n in ast.walk(ast.parse(read(os.path.basename(path)))):
                if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == "env_number":
                    out.add(tuple(ast.literal_eval(a) for a in n.args[:4]))
        return out

    def test_defaults_and_ranges_are_the_codes(self):
        text = read("README.md")
        table = text.split("\n## Configuration\n", 1)[1].split("\n## ", 1)[0]
        rows = {ln.split("|")[1]: ln for ln in table.splitlines() if ln.startswith("| `")}
        example = read(".env.example")
        settings = self.settings()
        self.assertGreaterEqual(len({s[0] for s in settings}), 20)
        for name, default, low, high in sorted(settings):
            cell, row = next((c, r) for c, r in rows.items() if f"`{name}`" in c)
            names = re.findall(r"`([A-Z0-9_]+)`", cell)
            defaults = re.findall(r"`([^`]*)`", row.split("|")[2])
            self.assertEqual(defaults[names.index(name)], self.shown(default), name)
            span = f"{self.shown(low)} to {self.shown(high)}"
            if len(names) > 1 and f"`{name}` outside {span}" not in table:
                own = re.sub(r"`[A-Z0-9_]+` outside [\d.]+ to [\d.]+", "", row.split("|")[3])   # other settings'
                spans = re.findall(r"(-?[\d.]+ to -?[\d.]+)", own)
                self.assertEqual(spans[names.index(name)] if len(spans) > 1 else spans[0], span, name)
            else:
                self.assertTrue(span in row or f"`{name}` outside {span}" in table, f"{name}: {span}")
            m = re.search(rf"(?m)^{name}=(.*)$", example)
            if m:
                self.assertEqual(m.group(1), self.shown(default), name)

    def test_every_inbox_key_is_documented(self):
        js = read("app.js")
        handler = js.split("document.onkeydown", 1)[1].split("\n};", 1)[0]
        keys = set(re.findall(r'e\.key === "(.)"', handler)) - {" "}
        self.assertGreaterEqual(keys, {"j", "k", "e", "s", "#", "u", "/"})
        inbox_row = next(ln for ln in read("README.md").splitlines() if ln.startswith("| **Inbox** |"))
        hint = re.search(r"Keys: ([^<]*)<", read("index.html")).group(1)
        for k in sorted(keys):
            self.assertIn(f"`{k}`", inbox_row, f"README Inbox keys miss {k}")
            self.assertRegex(hint, rf"(^|[ /]){re.escape(k)}([ /]|$)", f"index.html key hint misses {k}")


class Quadlet(unittest.TestCase):
    def test_it_is_hardened_local_only_and_health_checked_deeply(self):
        unit = read("deploy", "zero-sum.container.in")
        for line in ("PublishPort=127.0.0.1:@PORT@:8080", "ReadOnly=true", "DropCapability=ALL", "NoNewPrivileges=true",
                     "UserNS=auto", "EnvironmentFile=@ENV_FILE@", "Restart=always"):
            self.assertIn("\n" + line + "\n", unit, line)
        self.assertRegex(unit, r"\nHealthCmd=.*healthz\?deep=1")
        self.assertNotRegex(unit, r"(?m)^(Environment=|.*PASSWORD|.*SECRET=)")   # no values in the unit, only the env file

    def test_the_port_the_definitions_publish_is_the_one_the_docs_say_to_keep(self):
        # compose and the quadlet publish container port 8080 and the quadlet's health check asks 8080, so a PORT
        # set to anything else in the env file leaves the app unreachable and "unhealthy": the docs must say so
        self.assertIn(":8080", read("compose.zero-sum.yml"))
        self.assertIn(":8080", read("deploy", "zero-sum.container.in"))
        row = next(ln for ln in read("README.md").splitlines() if ln.startswith("| `PORT` |"))
        self.assertIn("leave it at 8080", row)
        line = next(ln for ln in read("deploy", "env.contract").splitlines() if ln.startswith("PORT "))
        self.assertIn("leave it at 8080", line)

    def test_the_image_runs_unprivileged_and_ships_the_split_modules(self):
        cf = read("Containerfile")
        self.assertIn("USER 65534:65534", cf)
        self.assertIn("COPY *.py *.html *.js grants.sql inbox-zero.version /app/", cf)   # izdb.supported_release()


class ReadmeLinks(unittest.TestCase):
    def test_every_link_in_the_readme_goes_somewhere(self):
        text = read("README.md")
        # GitHub's heading anchors: lower case, punctuation dropped, spaces as hyphens
        anchors = {re.sub(r"[^\w\- ]", "", h.strip().lower()).replace(" ", "-")
                   for h in re.findall(r"^#+ (.+)$", text, re.M)}
        for a in re.findall(r"\]\(#([^)]+)\)", text):
            self.assertIn(a, anchors)
        for path in re.findall(r"\]\(([^)#:]+)\)", text):
            self.assertTrue(os.path.exists(os.path.join(ROOT, path)), path)


if __name__ == "__main__":
    unittest.main()
