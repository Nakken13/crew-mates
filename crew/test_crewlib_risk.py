# -*- coding: utf-8 -*-
"""Tests for crewlib/risk.py and its use by `close --phase pre`."""
import sys
import time

import pytest

import crew_hook as h
from crewlib import risk
from test_crew_hook import _close_setup, _git, _wr, repo  # noqa: F401

PRICING = "def total(price, rate):\n    return round(price * rate, 2)\n"


def _write(root, rel, text, commit=False):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if commit:
        _git(root, "add", "--", rel)
        _git(root, "commit", "-qm", f"add {rel}")


def _policy(ctx, line):
    (ctx / "TESTS_POLICY.md").write_text(f"# Test policy\n\nLevel: light\n\n{line}\n\n## Risky zones\n\nProse.\n",
                                         encoding="utf-8")


def _signals(text, path="src/a.py"):
    """{label: level} for a new file with this content."""
    clean = risk.without_comments(text, "." + path.rsplit(".", 1)[-1])
    return {s[1]: s[0] for s in risk.content_signals({path: dict(enumerate(clean, 1))})}


# --- levels of the size rules ---

@pytest.mark.parametrize("changes, level, depth", [
    ({}, "R0", "quick"),
    ({"docs/a.md": 900}, "R0", "quick"),
    ({"src/a.py": 10}, "R1", "quick"),
    ({"src/test_a.py": 900}, "R1", "quick"),
    ({"src/a.py": 50}, "R2", "standard"),
    ({"skills/x/SKILL.md": 2}, "R2", "standard"),
    ({"package.json": 1}, "R2", "standard"),
    ({"src/a.py": 401}, "R3", "deep"),      # big: the depth of the size rules is kept
    ({"src/auth/a.py": 1}, "R4", "deep"),
])
def test_size_rules_are_the_base(changes, level, depth):
    r = risk.assess(changes)
    assert (r["level"], r["depth"]) == (level, depth)
    size, _, reasons, _ = h._close_size(changes)
    assert r["depth"] == size and r["reasons"] == reasons


# --- risky zones ---

@pytest.mark.parametrize("line, path, expected", [
    ("Risky zones: billing (`src/billing/`)", "src/billing/x.py", "`src/billing`"),
    ("Zones risquées : `src/billing/`", "src/billing/deep/x.py", "`src/billing`"),
    ("**Risky zones:** `./pricing.py`", "web/pricing.py", "`pricing.py`"),
    ("Risky zones: `src/*/rules.py`", "src/a/rules.py", "`src/*/rules.py`"),
    ("Risky zones: `src/{a,b}/`", "src/b/x.py", "`src/{a,b}`"),
    ("Risky zones: pricing rules, sign-up", "src/pricing.py", '"pricing"'),
    ("Risky zones: (billing, pricing)", "src/billing.py", '"billing"'),
    ("Risky zones: (`src/billing/`)", "src/billing/x.py", "`src/billing`"),
    ("Risky zones: `app/[id]/page.tsx`", "app/[id]/page.tsx", "`app/[id]/page.tsx`"),
    ("Risky zones: `**/billing/**`", "billing/x.py", "`**/billing/**`"),
    ("Risky zones: `**/billing`", "a/b/billing/x.py", "`**/billing`"),
    ("Risky zones:\n\n- `src/billing/`\n- currencies", "src/currency.py", '"currencies"'),
    ("Risky zones: taxes", "src/tax.py", '"taxes"'),
    ("Risky zones: invoices", "src/InvoiceForm.tsx", '"invoices"'),
    ("Risky zones: cookies", "src/cookie.py", '"cookies"'),
    ("Risky zones: batches", "src/batch.py", '"batches"'),
    ("Risky zones: cache", "src/caches.py", '"cache"'),
    ("Risky zones: None may break: billing", "src/billing.py", '"billing"'),
    ("Risky zones: données de santé", "app/sante/x.py", '"sante"'),
])
def test_risky_zones_raise_to_r3(line, path, expected):
    r = risk.assess({path: 1}, zones=risk.parse_zones(line))
    assert (r["level"], r["depth"]) == ("R3", "standard")
    assert any(expected in x and path in x for x in r["reasons"])


@pytest.mark.parametrize("line, path", [
    ("Risky zones: (none filled in)", "src/filled.py"),
    ("Zones risquées : (aucune renseignée)", "src/aucune.py"),
    ("Risky zones: none", "src/none.py"),
    ("Risky zones: none for now", "src/now.py"),
    ("Risky zones:\n\nBilling prose", "src/billing.py"),
    ("Level: light", "src/light.py"),
    ("(`Level:` and `Risky zones:` are read by the skills)", "src/skills.py"),
    ("Risky zones: `src/billing/`", "src/billing_old/x.py"),
    ("Risky zones: price", "src/enterprice.py"),            # whole words of a segment only
    ("Risky zones: user data in real time", "src/data/user.py"),
    ("Risky zones: pricing", "docs/pricing.md"),
    ("Risky zones: pricing", "src/test_pricing.py"),
])
def test_outside_the_risky_zones(line, path):
    assert risk.assess({path: 1}, zones=risk.parse_zones(line))["level"] in ("R0", "R1")


def test_a_test_folder_named_by_the_project_counts():
    assert risk.assess({"tests/e2e/a.py": 1}, zones=risk.parse_zones("Risky zones: `tests/e2e/`"))["level"] == "R3"


# --- content ---

@pytest.mark.parametrize("code, label, level", [
    ('db.execute("DROP TABLE users")', "destructive SQL", "R4"),
    ('db.execute("ALTER TABLE t DROP COLUMN c")', "destructive SQL", "R4"),
    ('db.execute("delete from users")', "SQL DELETE without WHERE", "R4"),
    ('db.execute("ALTER TABLE t ADD COLUMN c")', "SQL schema change", "R3"),
    ('db.execute("DROP INDEX i")', "SQL schema change", "R3"),
    ('db.execute("TRUNCATE users")', "destructive SQL", "R4"),
    ("if user.is_authenticated:", "permission or role check", "R3"),
    ('if user["role"] == "admin":', "permission or role check", "R3"),
    ("from subprocess import Popen", "shell execution", "R3"),
    ("Popen(cmd)", "shell execution", "R3"),
    ("await asyncio.create_subprocess_shell(c)", "shell execution", "R3"),
    ("return round(\n    price * n, 2)", "price or amount rounding", "R3"),
    ("if user.is_admin:", "permission or role check", "R3"),
    ("if user.role == 'x':", "permission or role check", "R3"),
    ("if has_permission(u):", "permission or role check", "R3"),
    ("ok = check_password(p)", "token, password or crypto", "R3"),
    ("t = refresh_token(s)", "token, password or crypto", "R3"),
    ("with threading.Lock():", "lock, thread or transaction", "R3"),
    ("db.rollback()", "lock, thread or transaction", "R3"),
    ('db.execute("BEGIN IMMEDIATE")', "lock, thread or transaction", "R3"),
    ("subprocess.run(cmd)", "shell execution", "R3"),
    ("os.system(cmd)", "shell execution", "R3"),
    ("return round(unit_price * n, 2)", "price or amount rounding", "R3"),
    ('label = f"{round(price, 2)} EUR"', "price or amount rounding", "R3"),
])
def test_content_signals(code, label, level):
    assert _signals(code)[label] == level


@pytest.mark.parametrize("code, path", [
    ("const t = (price * n).toFixed(2)", "a.ts"),
    ("const totalAmount = Math.round(x)", "a.ts"),
    ("const t = `${price.toFixed(2)} EUR`", "a.tsx"),
    ("const t = roundPrice(x)", "a.ts"),
    ("const t = Math.floor(unitTax * n)", "a.ts"),
])
def test_rounding_in_typescript(code, path):
    assert "price or amount rounding" in _signals(code, path)


@pytest.mark.parametrize("code, path", [
    ("x = 1  # subprocess.run(price)", "a.py"),
    ('def f():\n    """DROP TABLE users\n    subprocess.run\n    """\n    return 1', "a.py"),
    ('"""DROP TABLE users"""', "a.py"),
    ("/* DROP TABLE x\n subprocess.run() */ const a = 1", "a.ts"),
    ("const a = 1 // is_admin", "a.ts"),
    ("SELECT 1 -- DROP TABLE x", "a.sql"),
    ("message = 'enter your password'", "a.py"),
    ("const m = /x/.exec(line)", "a.ts"),
    ('<a role="button">', "a.tsx"),
    ("tokens = usage['input_tokens']", "a.py"),
    ("const RESET_TOKENS = 150_000", "a.ts"),
    ("const text = message.role ?? other", "a.ts"),
    ("syntax = round(x)", "a.py"),
    ('db.execute("DELETE FROM t WHERE id = ?")', "a.py"),
    ("DELETE FROM t\nWHERE id = 1;", "a.sql"),
    ("DELETE FROM t\n\nWHERE id = 1;", "a.sql"),
    ('db.execute("DELETE FROM t "\n           "WHERE id = ?", (i,))', "a.py"),
    ('db.execute("""DELETE FROM t\n  WHERE id = ?""")', "a.py"),
    ("const background = price", "a.ts"),
    ('db.execute(\n    "DELETE FROM t WHERE id = ?", (i,))', "a.py"),
    ('db.execute(\n    "DELETE FROM t "\n    "WHERE id = ?", (i,))', "a.py"),
    ("const a = x / 2 /* execSync(c) */", "a.ts"),
    ("def f(\n    a):\n    r\"\"\"os.system(c)\"\"\"", "a.py"),
])
def test_no_signal(code, path):
    assert _signals(code, path) == {}


@pytest.mark.parametrize("code, path", [
    ('SQL = """\nDROP TABLE users\n"""', "a.py"),             # a string, not a docstring
    ('url = "http://x"; os.system(c)', "a.py"),
    ('const g = "src/*"\nexecSync(c)', "a.ts"),               # not the start of a comment
    ("// files in src/*\nexecSync(c)\n/* */", "a.ts"),
    ("// https://x/**\nexecSync(c)\n/* */", "a.ts"),
    ("const r = /[/*]/\nexecSync(c)", "a.ts"),               # a block that never closes is not a comment
    ("const t = `a\n/*\n`\nexecSync(c)\n/* */", "a.ts"),
    ('SQL = """\nTables:\n"""\nos.system(c)\nx = """a"""', "a.py"),
    ('d = {"a":\n"""DROP TABLE x"""}', "a.py"),
    ('db.execute(\n    "DELETE FROM t")', "a.py"),
    ("db.query(`DELETE FROM ${table}`)", "a.ts"),
    ('s.replace(/\\/*$/, "")\nexecSync(c)\n/** doc */', "a.ts"),
    ("const r = /[/*]/\nexecSync(c)\n/** doc */", "a.ts"),
    ("/*\n" + "x" * 2000 + "*/\nexecSync(c)\n/* */", "a.ts"),
    ("n=${x#y}; eval \"$c\"", "a.sh"),
    ("const cp = require('child_process')", "a.ts"),
    ("cmd := exec.Command(name)", "a.go"),
    ("if (user.roles.includes('admin')) {}", "a.ts"),
    ('db.execute("DELETE FROM sessions")\ndb.execute("UPDATE t SET a=1 WHERE id=2")', "a.py"),
    ('db.execute("DELETE FROM sessions")\nq = f(WHERE)', "a.py"),
    ("DELETE FROM a;\nSELECT 1 FROM b WHERE c;", "a.sql"),    # the WHERE of another statement
])
def test_signal_not_hidden(code, path):
    assert _signals(code, path)


# --- close_pre ---

def test_a_small_payment_rule_is_r3(repo):
    root = _close_setup(repo)
    _write(root, "src/a/pricing.py", PRICING)
    r = h.close_pre("t.md")
    assert (r["risk"], r["size"]) == ("R3", "standard")
    assert any("price or amount rounding: src/a/pricing.py:2" in x for x in r["risk_reasons"])
    assert any("risk R3" in x for x in r["reasons"])


@pytest.mark.parametrize("rel", ["docs/pricing.md", "src/a/test_pricing.py", "dist/pricing.js", "src/a/x.min.js",
                                 "src/a/data.json"])
def test_same_text_elsewhere_raises_nothing(repo, rel):
    root = _close_setup(repo)
    _write(root, rel, PRICING)
    r = h.close_pre("t.md")
    assert r["risk"] in ("R0", "R1") and r["size"] == "quick"


@pytest.mark.parametrize("first, level", [
    ("# Code generated by x. DO NOT EDIT.", "R1"), ("# auto-generated file", "R1"), ("x = 1  # DO NOT EDIT", "R3")])
def test_only_a_generated_header_exempts_the_file(repo, first, level):
    root = _close_setup(repo)
    _write(root, "src/a/x.py", first + "\n" + PRICING)
    assert h.close_pre("t.md")["risk"] == level


def test_openers_that_never_close_are_searched_once():
    text = "const a = src/*\n" * 20_000
    started = time.perf_counter()
    assert risk.without_comments(text, ".ts") == text.split("\n")
    assert time.perf_counter() - started < 1.5


def test_only_added_lines_are_read(repo):
    root = _close_setup(repo, branch=False)
    _write(root, "src/a/pricing.py", PRICING + "\nx = 1\n", commit=True)
    _write(root, "src/a/old.py", PRICING, commit=True)
    _git(root, "checkout", "-qb", "feat")
    _write(root, "src/a/pricing.py", PRICING + "\nx = 2\n")
    (root / "src/a/old.py").unlink()
    assert h.close_pre("t.md")["risk"] == "R1"
    _write(root, "src/a/pricing.py", PRICING.replace("2)", "3)") + "\nx = 2\n", commit=True)
    assert h.close_pre("t.md")["risk"] == "R3"


def test_a_deletion_adds_nothing(repo):
    root = _close_setup(repo, branch=False)
    _write(root, "src/a/x.py", "a = 1\nsubprocess.run(c)\nb = 2\n", commit=True)
    _git(root, "checkout", "-qb", "feat")
    _write(root, "src/a/x.py", "a = 1\nsubprocess.run(c)\n")
    assert h.close_pre("t.md")["risk"] == "R1"


def test_long_lines_are_skipped_and_said(repo):
    root = _close_setup(repo)
    _write(root, "src/a/x.py", 'x = "' + '\\"' * 100_000 + "\n" + "round " * 160 + "\n")
    started = time.perf_counter()
    r = h.close_pre("t.md")
    assert time.perf_counter() - started < 5
    assert r["risk"] == "R1" and any("src/a/x.py:1" in x and "not read" in x for x in r["risk_reasons"])


def test_a_comment_opened_above_the_change_is_known(repo):
    root = _close_setup(repo, branch=False)
    _write(root, "src/a/x.ts", "/*\n one\n*/\nconst a = 1\n", commit=True)
    _git(root, "checkout", "-qb", "feat")
    _write(root, "src/a/x.ts", "/*\n execSync(c)\n*/\nconst a = 1\n")
    assert h.close_pre("t.md")["risk"] == "R1"


def test_added_lines_that_look_like_diff_headers(repo):
    root = _close_setup(repo, branch=False)
    _write(root, "src/a/x.sql", "SELECT 1;\n", commit=True)
    _git(root, "checkout", "-qb", "feat")
    _write(root, "src/a/x.sql", "SELECT 1;\n++ b/other\n@@ -1 +1 @@\nDROP TABLE t;\n")
    r = h.close_pre("t.md")
    assert (r["risk"], r["size"]) == ("R4", "deep")
    assert any("src/a/x.sql:4" in x for x in r["risk_reasons"])


def test_diff_settings_of_the_user_change_nothing(repo):
    root = _close_setup(repo, branch=False)
    _write(root, "src/a/é x.py", "a = 1\n", commit=True)
    _git(root, "checkout", "-qb", "feat")
    for key, value in (("diff.noprefix", "true"), ("diff.external", "false"), ("diff.interHunkContext", "9"), ("color.diff", "always")):
        _git(root, "config", key, value)
    _write(root, "src/a/é x.py", "a = 1\nos.system(c)\n")
    assert any("src/a/é x.py:2" in x for x in h.close_pre("t.md")["risk_reasons"])


def test_binary_and_huge_diffs_are_said(repo, monkeypatch):
    root = _close_setup(repo)
    (root / "src").mkdir()
    (root / "src/x.py").write_bytes(b"subprocess.run\0\n")
    r = h.close_pre("t.md")
    assert r["risk"] == "R1" and any("content not read" in x and "src/x.py" in x for x in r["risk_reasons"])
    _git(root, "add", "src/x.py")
    assert any("content not read" in x and "src/x.py" in x for x in h.close_pre("t.md")["risk_reasons"])
    monkeypatch.setattr(risk, "MAX_LINES", 3)
    _write(root, "src/y.py", PRICING * 2)
    r = h.close_pre("t.md")
    assert r["risk"] == "R1" and any("more than 3" in x for x in r["risk_reasons"])


def test_risky_zones_of_the_project_are_read(repo):
    root = _close_setup(repo)
    _policy(repo[2], "Risky zones: loyalty points")
    _write(root, "src/a/loyalty.py", "x = 1\n")
    r = h.close_pre("t.md")
    assert (r["risk"], r["size"]) == ("R3", "standard")


@pytest.mark.parametrize("line, lines, level, size", [
    ("Risk: R4", 1, "R4", "deep"),
    ("ID: V2-15 · Priority: P1 · Risk: R3 (engine) · Complexity: M", 1, "R3", "standard"),
    ("Risque : R4", 1, "R4", "deep"),
    ("- **Risk:** `R2`", 1, "R2", "standard"),
    ("Risk: R0", 60, "R2", "standard"),   # never lowers
    ("Risk: high", 1, "R1", "quick"),
    ("Do not write Risk: R4 here", 1, "R1", "quick"),
])
def test_risk_line_of_the_task(repo, line, lines, level, size):
    root = _close_setup(repo, body=f"# T\n{line}\nZone : `src/a/`\n- [x] done\n")
    _wr(root, "src/a/x.py", lines)
    r = h.close_pre("t.md")
    assert (r["risk"], r["size"]) == (level, size)


@pytest.mark.parametrize("floor, lines, size", [("deep", 1, "deep"), ("standard", 1, "standard"), ("quick", 60, "standard")])
def test_review_floor_only_raises(repo, floor, lines, size):
    root = _close_setup(repo, branch=False)
    _write(root, "crew/CLAUDE_CONTEXT/CREW_CONFIG.md", f"review_floor : {floor}\n", commit=True)
    _git(root, "checkout", "-qb", "feat")
    _wr(root, "src/a/x.py", lines)
    r = h.close_pre("t.md")
    assert r["size"] == size
    assert r["risk"] == ("R1" if lines == 1 else "R2")  # a preference on the review is not a risk
    assert any("review_floor" in x for x in r["reasons"]) == (floor != "quick")


@pytest.mark.parametrize("broken", [False, True])
def test_without_the_module_the_size_rules_decide(repo, monkeypatch, broken):
    root = _close_setup(repo)
    _write(root, "src/a/pricing.py", PRICING)
    if broken:
        monkeypatch.setattr(risk, "review", lambda *a: 1 / 0)
    else:
        monkeypatch.setitem(sys.modules, "crewlib.risk", None)
    r = h.close_pre("t.md")
    assert r["ok"] and (r["size"], r["risk"]) == ("quick", None)
    assert all("base == HEAD" in x for x in r["reasons"])
    assert "not assessed" in r["risk_reasons"][0]


def test_a_failure_on_the_content_keeps_the_other_raises(repo, monkeypatch):
    root = _close_setup(repo, body="# T\nRisk: R4\n- [x] done\n")
    _write(root, "src/a/pricing.py", PRICING)
    for name in ("content_signals", "start_diff"):
        with monkeypatch.context() as m:
            m.setattr(risk, name, lambda *a: 1 / 0)
            r = h.close_pre("t.md")
        assert (r["risk"], r["size"]) == ("R4", "deep")
        assert any("content not read" in x for x in r["risk_reasons"])


def test_without_git_the_floor_is_standard(repo, monkeypatch, tmp_path_factory):
    _close_setup(repo)
    monkeypatch.setattr(h, "ROOT", tmp_path_factory.mktemp("nogit"))
    monkeypatch.setattr(h, "MAIN_ROOT", repo[0])
    r = h.close_pre("t.md")
    assert (r["risk"], r["size"]) == ("R2", "standard")
