# -*- coding: utf-8 -*-
"""Tests for crewlib/contracts.py and its use by `close --phase pre` and `lint`."""
import json
import pathlib
import re
import time

import pytest

import crew_hook as h
import crew_tools
from crewlib import contracts
from test_crew_hook import _close_setup, _codes, _put, _wr, repo  # noqa: F401

NAMES = ["algorithm", "backend", "database", "docs", "frontend", "tooling"]


def _task(*lines, profile="backend", extra=""):
    return f"# T\nZone : `src/`\nProfile: {profile}\n{extra}\n- [x] done\n\n## Evidence\n" + "".join(f"{x}\n" for x in lines)


def _all(status, profile="backend"):
    return [f"- {c}: {status}" for c in contracts.criteria([profile])[0]]


def _project(ctx, text):
    (ctx / "QUALITY_PROFILES.md").write_text(text, encoding="utf-8")


# --- shipped profiles ---

def test_the_six_profiles_are_shipped():
    assert contracts.profile_names() == NAMES


@pytest.mark.parametrize("name", NAMES)
def test_a_shipped_profile_is_complete(name):
    text = (contracts.PROFILES / f"{name}.md").read_text(encoding="utf-8")
    rows, warnings = contracts.parse_criteria(text, name)
    assert warnings == [] and 6 <= len(rows) <= 12
    assert len(rows) == len(re.findall(r"^\s*[-*] ", text, re.MULTILINE))
    for row in rows.values():
        assert row["text"] and row["kinds"]
    levels = {row["from"] for row in rows.values()}
    assert "R4" in levels and not levels & {"R0"}  # R0: no contract asked


def test_a_criterion_shared_by_two_profiles_reads_the_same():
    seen = {}
    for name in NAMES:
        for cid, row in contracts.criteria([name])[0].items():
            assert seen.setdefault(cid, row) == row, cid


# --- reading the task ---

@pytest.mark.parametrize("line, expected", [
    ("Profile: backend", ["backend"]),
    ("**Profile:** `backend`, `docs`", ["backend", "docs"]),
    ("Profile : Backend + docs", ["backend", "docs"]),
    ("- Profile: backend and docs", ["backend", "docs"]),
    ("ID: 1 · Profile: backend · Risk: R4", ["backend"]),
    ("Profile: backend\nProfile: docs, backend", ["backend", "docs"]),
    ("Profile: backend (the API only)", ["backend"]),
    ("Profile: none", []),
    ("Profile:\nbackend", []),
    ("The Profile: backend line", []),
    ("<!-- Profile: backend -->", []),
    ("```\nProfile: backend\n```", []),
    ("Profiles: backend, docs", ["backend", "docs"]),
    ("profile: backend — the API", ["backend"]),
    ("Profile: backend | Risk: R4", ["backend"]),
    ("Profile: page shows the backend avatar", ["page"]),  # prose: reported as unknown, activates nothing
    ("Use `<!--` here\nProfile: backend\nand `-->` there", ["backend"]),
    ("```x``` is inline\nProfile: backend\n```\ncode\n```", ["backend"]),
    ("````\n```\nx\n```\nProfile: backend\n````", []),
    ("```\nProfile: backend", []),
])
def test_profile_line(line, expected):
    assert contracts.profiles(contracts.visible(line)) == expected


@pytest.mark.parametrize("line, status, proof", [
    ("- a: PASS — 12 passed", "PASS", "12 passed"),
    ("- `a`: **PASS** - 12 passed", "PASS", "12 passed"),
    ("* [x] a : pass – 12 passed", "PASS", "12 passed"),
    ("- a: PASS: 12 passed", "PASS", "12 passed"),
    ("- a: NOT RUN — no database here", "NOT RUN", "no database here"),
    ("- a: NOT APPLICABLE — no UI", "NOT APPLICABLE", "no UI"),
    ("- a: REQUIRES USER VALIDATION — on a phone", "REQUIRES USER VALIDATION", "on a phone"),
    ("- a: BLOCKED", "BLOCKED", ""),
    ("- **a:** PASS (12 passed)", "PASS", "(12 passed)"),
    ("- a — FAIL — 3 failed", "FAIL", "3 failed"),
    ("1. a: FAIL — 3 failed", "FAIL", "3 failed"),
    ("+ a: FAIL — 3 failed", "FAIL", "3 failed"),
    ("### Backend\n- a: FAIL — 3 failed", "FAIL", "3 failed"),
    ("- a: PASS\n  ```\n  12 passed\n  - b: FAIL — x\n  ```", "PASS", "12 passed - b: FAIL — x"),
    ("- a: PASS\n  ```\n  ```", "PASS", ""),
    ("- a: pass rate 40%, 6 broken", None, ""),
    ("- a: PASS / FAIL", None, ""),
    ("- a: PASS - FAIL", "PASS", ""),
    ("- a: PASS\n  - ```\n    12 passed\n    ```", "PASS", "12 passed"),
    ("- a: PASS —\n  - pytest\n  - 12 passed", "PASS", "pytest 12 passed"),
    ("- a: PASSED — 12 passed", None, ""),
    ("- a: RÉUSSI — 12", None, ""),
    ("- a:", None, ""),
])
def test_evidence_line(line, status, proof):
    rows, unread = contracts.evidence_lines("## Evidence\n" + line)
    assert unread == []
    assert [(r["id"], r["status"], r["proof"]) for r in rows] == [("a", status, proof)]


def test_only_the_evidence_section_is_read():
    text = "- a: PASS — x\n## Evidence\n- b: PASS — x\n## Notes\n- c: PASS — x\n"
    assert [r["id"] for r in contracts.evidence_lines(text)[0]] == ["b"]
    assert [r["id"] for r in contracts.evidence_lines(text.replace("Evidence", "Evidence:"))[0]] == ["b"]


@pytest.mark.parametrize("second", [" - b: FAIL — x", "  - b: FAIL — x", "    - b: FAIL — x"])
def test_an_indented_item_is_not_the_proof_of_the_previous_one(second):
    rows, _ = contracts.evidence_lines("## Evidence\n- a: PASS — ok\n" + second, {"a", "b"})
    assert [(r["id"], r["status"]) for r in rows] == [("a", "PASS"), ("b", "FAIL")]


def test_a_breakdown_under_a_criterion_is_its_proof():
    lines = _all("PASS — done")
    at = lines.index("- tests-pass: PASS — done")
    lines[at] = "- tests-pass: PASS\n  - unit: PASS — 12 passed\n  - access: 3 passed"  # `access`: also a criterion
    out = contracts.evaluate(_task(*lines), "R4")
    assert out["blocking"] is False and out["warnings"] == []
    lines[at] += "\n  - api: FAIL — 1 failed"
    assert any("api: FAIL" in w for w in contracts.evaluate(_task(*lines), "R4")["warnings"])


@pytest.mark.parametrize("line", ["- tests-pass: ❌ FAIL — 3", "- tests-pass: FAIL 3 failed", "tests-pass: FAIL — 3"])
def test_an_indented_criterion_that_cannot_be_read_is_reported(line):
    out = contracts.evaluate(_task("- input-errors: PASS — ok", "  " + line), "R3")
    assert any("tests-pass" in w for w in out["warnings"])


@pytest.mark.parametrize("title", ["## Evidence (backend)", "## 4. Evidence", "### **Evidence**"])
def test_a_decorated_heading_is_the_evidence_section(title):
    assert [r["id"] for r in contracts.evidence_lines(title + "\n- a: FAIL — x")[0]] == ["a"]


@pytest.mark.parametrize("line", ["- it FAILS sometimes", "| tests-pass | FAIL | 3 |", "tests-pass: FAIL — 3"])
def test_a_line_that_cannot_be_read_is_reported(line):
    text = _task(line)
    assert any(line in w for w in contracts.evaluate(text, "R3")["warnings"])
    assert [code for code, _ in contracts.lint(text)] == ["evidence_unread"]


def test_a_code_block_never_closed_is_reported():
    assert any("never closed" in w for w in contracts.evaluate(_task("```", "- tests-pass: FAIL — x"), "R3")["warnings"])


@pytest.mark.parametrize("text", [
    "- " + "_" * 50000, "# a" + " " * 50000 + "b", "<!--" * 20000, "- a: PASS" + " " * 50000 + "x", "`" * 50000,
    "- a" + "-" * 50000, "Profile:" + " " * 50000 + "x", "Evidence override:" + "*" * 50000, "` " * 30000], ids=range(9))
def test_a_hostile_line_is_read_quickly(text):
    start = time.perf_counter()
    contracts.evaluate(_task(text, text), "R4")
    assert time.perf_counter() - start < 3


# --- evaluation ---

def test_without_profile_nothing_is_asked():
    out = contracts.evaluate("# T\n## Evidence\n- api: FAIL — x\n", "R3")
    assert out["required"] == [] and out["warnings"] == [] and out["blocking"] is False


def test_r4_without_profile_warns_and_does_not_block():
    out = contracts.evaluate("# T\n", "R4")
    assert out["blocking"] is False and "Profile:" in out["warnings"][0]


def test_required_grows_with_the_risk():
    sizes = [len(contracts.evaluate(_task(), level)["required"]) for level in ("R0", "R1", "R2", "R3", "R4")]
    assert sizes[0] == 0 and sizes == sorted(sizes) and sizes[1] < sizes[2] < sizes[3] < sizes[4]


def test_missing_lines_block_only_at_r4():
    for level, blocking in (("R2", False), ("R3", False), ("R4", True)):
        out = contracts.evaluate(_task(), level)
        assert out["missing"] == out["required"] and out["blocking"] is blocking


@pytest.mark.parametrize("status", ["NOT RUN — later", "BLOCKED — no access", "PASS", "PASS —", "PASS — n/a", "PASS — <proof>",
                                    "NOT APPLICABLE", "OK — fine"])
def test_one_unmet_mandatory_line_blocks_at_r4(status):
    lines = _all("PASS — done")
    cid = contracts.evaluate(_task(), "R4")["required"][0]
    lines[lines.index(f"- {cid}: PASS — done")] = f"- {cid}: {status}"
    out = contracts.evaluate(_task(*lines), "R4")
    assert out["blocking"] is True and out["missing"] == []
    assert out["blocked" if status.startswith("BLOCKED") else "not_run"] == [cid]
    assert contracts.evaluate(_task(*lines), "R3")["blocking"] is False


def test_everything_proved_does_not_block():
    out = contracts.evaluate(_task(*_all("PASS — done")), "R4")
    assert out["blocking"] is False and out["warnings"] == []


def test_a_mandatory_fail_blocks_below_r4_an_optional_one_does_not():
    low = contracts.evaluate(_task(), "R1")["required"][0]
    high = next(c for c in contracts.evaluate(_task(), "R4")["required"]
                if c not in contracts.evaluate(_task(), "R1")["required"])
    assert contracts.evaluate(_task(f"- {low}: FAIL — 2 failed"), "R1")["blocking"] is True
    out = contracts.evaluate(_task(f"- {high}: FAIL — 2 failed"), "R1")
    assert out["failed"] == [high] and out["blocking"] is False


def test_user_validation_is_listed_and_never_a_pass():
    lines = _all("REQUIRES USER VALIDATION — try it")
    out = contracts.evaluate(_task(*lines), "R4")
    assert out["user_validation"] == list(contracts.criteria(["backend"])[0])
    assert out["blocking"] is True
    assert any("does not accept" in w for w in out["warnings"])  # a test criterion is not the user's to check


def test_user_validation_is_enough_where_the_criterion_accepts_it():
    lines = _all("PASS — done", "frontend")
    lines[lines.index("- rendered: PASS — done")] = "- rendered: REQUIRES USER VALIDATION — on a phone"
    out = contracts.evaluate(_task(*lines, profile="frontend"), "R4")
    assert out["user_validation"] == ["rendered"] and out["blocking"] is False and out["warnings"] == []


def test_docs_alone_at_r4_is_reported():
    assert any("`docs`" in w for w in contracts.evaluate(_task(profile="docs"), "R4")["warnings"])
    assert contracts.evaluate(_task(profile="docs"), "R3")["warnings"] == []


def test_two_lines_for_one_criterion_keep_the_worst():
    out = contracts.evaluate(_task("- tests-pass: PASS — 3 passed", "- tests-pass: FAIL — 1 failed"), "R1")
    assert out["failed"] == ["tests-pass"] and any("more than one line" in w for w in out["warnings"])


def test_unknown_criterion_and_unknown_status_are_reported():
    out = contracts.evaluate(_task("- nope: PASS — x", "- tests-pass: RÉUSSI — x"), "R1")
    assert out["unknown"] == ["nope"] and out["not_run"] == ["tests-pass"]
    assert any(all(s in w for s in contracts.STATUSES) for w in out["warnings"])


def test_unknown_profile_warns_and_the_known_one_still_counts():
    out = contracts.evaluate(_task(profile="backend, bakend"), "R4")
    assert out["profiles"] == ["backend"] and out["blocking"] is True
    assert any("bakend" in w and "tooling" in w for w in out["warnings"])


@pytest.mark.parametrize("line, reason", [
    ("Evidence override: demo tonight, tested by hand", "demo tonight, tested by hand"),
    ("- **Evidence override:** `x` accepted", "`x` accepted"),
    ("Evidence override:", None),
    ("Evidence override: <reason>", None),
    ("Evidence override: no", None),
    ("Evidence override: **no**", None),
    ("````\n```\nx\n```\nEvidence override: sample\n````", None),
])
def test_override(line, reason):
    out = contracts.evaluate(_task("- tests-pass: FAIL — 1 failed", extra=line), "R4")
    assert out["override"] == reason and out["blocking"] is (reason is None)
    if reason:
        assert reason in out["history_line"] and "tests-pass" in out["history_line"]
    else:
        assert out["history_line"] is None
        assert any("without a reason" in w for w in out["warnings"]) is not line.startswith("`")


def test_an_override_with_nothing_to_override_asks_for_no_history_line():
    out = contracts.evaluate(_task(*_all("PASS — done"), extra="Evidence override: x"), "R4")
    assert out["history_line"] is None


# --- criteria of the project ---

def test_a_project_adds_criteria(repo):
    _project(repo[2], "# Ours\n\n## backend\n- `tenant` (R1: test): No data of another customer.\n")
    out = contracts.evaluate(_task(), "R1")
    assert "tenant" in out["required"] and "tests-pass" in out["required"]


def test_a_project_can_make_a_criterion_stricter_never_weaker(repo):
    base = contracts.criteria(["backend"])[0]
    strict = next(c for c in base if base[c]["from"] == "R4")
    _project(repo[2], f"## backend\n- `tests-pass` (R4: user): Whatever.\n- `{strict}` (R1: test): Always.\n")
    rows, warnings = contracts.criteria(["backend"])
    assert rows["tests-pass"] == base["tests-pass"] and rows[strict]["from"] == "R1"
    assert any("tests-pass" in w for w in warnings)


def test_a_broken_project_file_warns_and_does_not_block(repo):
    _project(repo[2], "## backend\n- `x` (R9: test): Bad level.\n- free text\n## mobile\n- `y` (R1: test): Z.\n")
    rows, warnings = contracts.criteria(["backend"])
    assert "x" not in rows and "y" not in rows and len(warnings) == 3


def test_an_unreadable_profile_warns_and_does_not_block(repo, monkeypatch, tmp_path):
    folder = tmp_path / "profiles"
    (folder / "backend.md").mkdir(parents=True)  # a folder: reading it fails
    monkeypatch.setattr(contracts, "PROFILES", folder)
    out = contracts.evaluate(_task(), "R4")
    assert out["blocking"] is False and any("cannot be read" in w for w in out["warnings"])


def test_a_wrongly_encoded_profile_does_not_cancel_the_others(monkeypatch, tmp_path):
    (tmp_path / "docs.md").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "backend.md").write_bytes((contracts.PROFILES / "backend.md").read_bytes())
    monkeypatch.setattr(contracts, "PROFILES", tmp_path)
    out = contracts.evaluate(_task(profile="docs, backend"), "R4")
    assert out["blocking"] is True and any("docs cannot be read" in w for w in out["warnings"])


# --- close --phase pre ---

def test_close_pre_r1_without_profile_only_gains_the_key(repo, monkeypatch):
    root = _close_setup(repo)
    _wr(root, "src/a/x.py", 5)
    after = h.close_pre("t.md")
    evidence = after.pop("evidence")
    monkeypatch.setattr(h, "_close_evidence", lambda *a: None)
    before = h.close_pre("t.md")
    before.pop("evidence")
    assert after == before and after["risk"] == "R1"
    assert evidence["blocking"] is False and evidence["warnings"] == []


def test_close_pre_r4_not_run_blocks_until_the_user_decides(repo):
    lines = _all("PASS — done")
    lines[0] = lines[0].replace("PASS — done", "NOT RUN — no time")
    root = _close_setup(repo, body=_task(*lines))
    _wr(root, "src/auth/x.py", 5)
    r = h.close_pre("t.md")
    assert r["risk"] == "R4" and r["evidence"]["blocking"] is True
    _put(repo[1], "CURRENT_TASKS", "t.md", _task(*lines, extra="Evidence override: accepted by the user"))
    r = h.close_pre("t.md")
    assert r["evidence"]["blocking"] is False and r["evidence"]["override"] == "accepted by the user"


@pytest.mark.parametrize("module", [None, "broken"])
def test_close_pre_works_without_the_module(repo, monkeypatch, module):
    _close_setup(repo, body=_task())
    real = h._crewlib
    fake = None if module is None else object()
    monkeypatch.setattr(h, "_crewlib", lambda name: fake if name == "contracts" else real(name))
    r = h.close_pre("t.md")
    assert r["ok"] and r["evidence"]["blocking"] is False and "not checked" in r["evidence"]["warnings"][0]


def test_an_unknown_risk_is_taken_from_the_size():
    assert h._close_evidence(contracts, None, "deep", _task())["blocking"] is True
    assert h._close_evidence(contracts, None, "standard", _task())["blocking"] is False


# --- lint ---

def test_lint_warns_on_unknown_profile_and_status(repo):
    _put(repo[1], "TODO", "a.md", _task("- tests-pass: DONE — x", profile="backend, bakend"))
    _put(repo[1], "TODO", "b.md", "# T\n## Evidence\n- a finding: some prose\n")  # no profile: free text
    report = h.lint_crew()
    assert _codes(report["warnings"]) == [("unknown_profile", "a.md"), ("unknown_status", "a.md")]
    assert report["errors"] == []


def test_lint_works_without_the_module(repo, monkeypatch):
    _put(repo[1], "TODO", "a.md", _task(profile="bakend"))
    monkeypatch.setattr(h, "_crewlib", lambda name: None)
    assert h.lint_crew()["warnings"] == []


# --- contracts check ---

def test_check_command(repo):
    root = _close_setup(repo, body=_task("- tests-pass: PASS"))
    _wr(root, "src/a/x.py", 5)
    code, text = crew_tools.run(["contracts", "check", "t"])
    out = json.loads(text)
    assert code == 0 and out["risk"] == "R1" and out["not_run"] == ["tests-pass"]
    assert out["criteria"]["tests-pass"]["kinds"]
    out = json.loads(crew_tools.run(["contracts", "check", "t.md", "--risk", "R4"])[1])
    assert out["risk"] == "R4" and out["blocking"] is True
    assert crew_tools.run(["contracts", "check", "nope"])[0] == 1
