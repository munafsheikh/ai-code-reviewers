"""Change classifier suite: diff model, rules, engines, selector, failure direction, CLI, drop-ins."""

import json
import textwrap

import pytest

from orchestrator import schema
from orchestrator.cli import validate
from orchestrator.cli.main import main
from orchestrator.engine import classifiers as clf
from orchestrator.evaluation import classifier_bench
from tests.conftest import ROOT

MIGRATION = """diff --git a/db/migration/V2__drop.sql b/db/migration/V2__drop.sql
new file mode 100644
--- /dev/null
+++ b/db/migration/V2__drop.sql
@@ -0,0 +1 @@
+DROP TABLE legacy;
"""
SOURCE = """diff --git a/app/a.py b/app/a.py
--- a/app/a.py
+++ b/app/a.py
@@ -1 +1 @@
-x = 1
+x = 2
"""


def _labels(diff, **kw):
    return clf.run_suite(diff, **kw)["labels"]


# --- diff model -------------------------------------------------------------------------


def test_parse_change_keeps_deletions_renames_and_removed_lines():
    diff = textwrap.dedent(
        """\
        diff --git a/old.md b/new.md
        similarity index 90%
        rename from old.md
        rename to new.md
        --- a/old.md
        +++ b/new.md
        @@ -3,2 +3,2 @@
         keep
        -gone
        +here
        diff --git a/t/x_test.go b/t/x_test.go
        deleted file mode 100644
        --- a/t/x_test.go
        +++ /dev/null
        @@ -1,2 +0,0 @@
        -package t
        -func TestX(t *testing.T) {}
        diff --git a/n.txt b/n.txt
        new file mode 100644
        --- /dev/null
        +++ b/n.txt
        @@ -0,0 +1 @@
        +hi
        """
    )
    files = {f.path: f for f in clf.parse_change(diff)}
    assert files["new.md"].status == "renamed" and files["new.md"].old_path == "old.md"
    assert files["new.md"].removed == [(4, "gone")] and files["new.md"].added == [(4, "here")]
    assert files["t/x_test.go"].status == "deleted" and len(files["t/x_test.go"].removed) == 2
    assert files["n.txt"].status == "added" and files["n.txt"].added == [(1, "hi")]


def test_parse_change_plain_diff_and_pure_rename():
    plain = "--- a/x.py\t2024\n+++ b/x.py\t2024\n@@ -1 +1 @@\n-a\n+b\n--- y.md\n+++ y.md\n@@ -1 +1 @@\n-c\n+d\n"
    assert [(f.path, f.status) for f in clf.parse_change(plain)] == [("x.py", "modified"), ("y.md", "modified")]
    rename = "diff --git a/a.sql b/b.sql\nsimilarity index 100%\nrename from a.sql\nrename to b.sql\n"
    assert [(f.path, f.status) for f in clf.parse_change(rename)] == [("b.sql", "renamed")]


def test_parse_change_git_hunk_line_that_looks_like_a_header():
    diff = "diff --git a/s.sql b/s.sql\n--- a/s.sql\n+++ b/s.sql\n@@ -1,2 +1,2 @@\n--- comment\n+++ other\n"
    (f,) = clf.parse_change(diff)
    assert f.removed == [(1, "-- comment")] and f.added == [(1, "++ other")]


def test_glob_hit_root_and_nested():
    assert clf.glob_hit("migrations/0001.py", ["**/migrations/*"])
    assert clf.glob_hit("a/b/README.md", ["README*"])
    assert not clf.glob_hit("src/app.py", ["docs/*"])


# --- rules and labels -------------------------------------------------------------------


def test_level_label_keeps_the_highest_value():
    diff = MIGRATION.replace("+DROP TABLE legacy;", "+CREATE TABLE t (id int);\n+DROP TABLE legacy;")
    labels = _labels(diff)
    assert labels["db-changes.db_impact"] == "destructive" and labels["db-changes.migration_changed"] is True


def test_evidence_points_at_the_line():
    doc = clf.run_suite(MIGRATION)
    db = next(c for c in doc["classifiers"] if c["id"] == "db-changes")
    hit = next(e for e in db["evidence"] if e["rule"] == "DB-011")
    assert hit == {"label": "db_impact", "rule": "DB-011", "path": "db/migration/V2__drop.sql", "line": 1, "detail": "DROP TABLE legacy;"}


def test_evidence_is_capped_per_label():
    body = "".join(f"+CREATE TABLE t{i} (id int);\n" for i in range(20))
    diff = f"diff --git a/s.sql b/s.sql\n--- a/s.sql\n+++ b/s.sql\n@@ -0,0 +1,20 @@\n{body}"
    db = next(c for c in clf.run_suite(diff)["classifiers"] if c["id"] == "db-changes")
    assert sum(e["label"] == "db_impact" for e in db["evidence"]) == clf.EVIDENCE_PER_LABEL


def test_all_files_scope_needs_every_file():
    assert _labels(SOURCE)["docs-changes.docs_only"] is False
    assert _labels("")["docs-changes.docs_only"] is False  # an empty change is not docs-only


def test_document_validates_and_flat_view_matches():
    doc = clf.run_suite(MIGRATION + SOURCE)
    assert schema.validate(doc, schema.load("labels")) == []
    for c in doc["classifiers"]:
        for k, v in c["labels"].items():
            assert doc["labels"][f"{c['id']}.{k}"] == v
    assert doc["change"] == {"files": 2, "paths": ["db/migration/V2__drop.sql", "app/a.py"]}


# --- failure direction ------------------------------------------------------------------


def test_broken_classifier_fails_towards_scrutiny(monkeypatch, capsys):
    def boom(rule, files):
        raise RuntimeError("bad rule")

    monkeypatch.setattr(clf, "evaluate_rule", boom)
    doc = clf.run_suite(SOURCE)
    db = next(c for c in doc["classifiers"] if c["id"] == "db-changes")
    assert db["status"] == "failed" and db["decided_by"] == "fallback" and "bad rule" in db["detail"]
    assert db["labels"] == {"db_change": True, "migration_changed": True, "db_impact": "destructive"}
    assert doc["labels"]["docs-changes.docs_only"] is False  # never passes as docs-only on failure
    assert schema.validate(doc, schema.load("labels")) == []


def test_selector_failure_runs_every_classifier(monkeypatch):
    monkeypatch.setattr(clf, "select", lambda *a: 1 / 0)
    doc = clf.run_suite("")
    assert doc["selector"]["status"] == "failed"
    assert {c["status"] for c in doc["classifiers"]} == {"ok"}
    assert len(doc["classifiers"]) == len(clf.load()) - 1


def test_not_required_classifiers_keep_defaults():
    doc = clf.run_suite(MIGRATION)
    cov = next(c for c in doc["classifiers"] if c["id"] == "coverage-change")
    assert cov["status"] == "not_required" and cov["labels"]["coverage_dropped"] is False


def test_coverage_unknown_without_reports():
    doc = clf.run_suite(SOURCE)
    cov = next(c for c in doc["classifiers"] if c["id"] == "coverage-change")
    assert cov["status"] == "ok" and cov["labels"]["coverage_dropped"] == "unknown"
    assert cov["labels"]["source_without_tests"] is True and cov["labels"]["coverage_before"] is None
    assert "coverage reports not given" in cov["detail"]


def test_unreadable_report_fails_the_classifier_not_the_run():
    doc = clf.run_suite(SOURCE, {"coverage_before": "garbage", "coverage_after": "garbage"})
    cov = next(c for c in doc["classifiers"] if c["id"] == "coverage-change")
    assert cov["status"] == "failed" and cov["labels"]["coverage_dropped"] == "unknown"


def test_given_reports_make_coverage_required():
    cobertura = '<coverage line-rate="0.5"/>'
    doc = clf.run_suite("", {"coverage_before": cobertura, "coverage_after": cobertura})
    cov = next(c for c in doc["classifiers"] if c["id"] == "coverage-change")
    assert cov["status"] == "ok" and cov["labels"]["coverage_delta"] == 0.0
    assert {"id": "coverage-change", "reason": "coverage input given"} in doc["selector"]["required"]


def test_only_bypasses_selector_and_rejects_unknown_ids():
    doc = clf.run_suite(SOURCE, only=["ticket-changes"])
    assert doc["selector"]["status"] == "explicit"
    assert [c["status"] for c in doc["classifiers"] if c["id"] == "ticket-changes"] == ["ok"]
    assert all(c["status"] == "not_required" for c in doc["classifiers"] if c["id"] != "ticket-changes")
    with pytest.raises(ValueError, match="nope"):
        clf.run_suite(SOURCE, only=["nope"])


# --- coverage reports -------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,want",
    [
        ('<?xml version="1.0"?><coverage line-rate="0.825"/>', 82.5),
        ('<report name="x"><counter type="LINE" missed="1" covered="3"/></report>', 75.0),
        ("TN:\nSF:a\nLF:4\nLH:1\nend_of_record\nSF:b\nLF:4\nLH:3\n", 50.0),
        ('{"totals": {"percent_covered": 91.5}}', 91.5),
        ('{"total": {"lines": {"pct": 64}}}', 64.0),
        ("TN:\nLF:0\nLH:0\n", 100.0),
    ],
)
def test_coverage_formats(text, want):
    assert clf.coverage_percent(text) == pytest.approx(want)


@pytest.mark.parametrize(
    "text",
    [
        '<!DOCTYPE x [<!ENTITY a "b">]><coverage line-rate="&a;"/>',
        "<html/>",
        "{}",
        "just text",
    ],
)
def test_coverage_rejects_unknown_or_entity_reports(text):
    with pytest.raises(ValueError):
        clf.coverage_percent(text)


# --- drop-ins and validation ------------------------------------------------------------

DROPIN = """
id = "ticket-changes"
version = "2.0.0"
interface = "acr.classifier/v1"
description = "Tickets live in requirements/."
decided_by = "rules"
inputs = ["diff"]

[labels.ticket_changed]
type = "bool"
description = "x"
default = false
on_failure = true

[[rules]]
id = "REQ-001"
label = "ticket_changed"
title = "Requirement changed"
paths = ["requirements/*"]
examples.paths = ["requirements/a.md"]
"""


def test_dropin_manifest_replaces_builtin(tmp_path, monkeypatch):
    (tmp_path / "ticket-changes").mkdir()
    (tmp_path / "ticket-changes" / "classifier.toml").write_text(DROPIN)
    monkeypatch.setenv("ACR_CLASSIFIERS_DIRS", str(tmp_path))
    diff = "diff --git a/requirements/a.md b/requirements/a.md\n--- a/requirements/a.md\n+++ b/requirements/a.md\n@@ -1 +1 @@\n-a\n+b\n"
    doc = clf.run_suite(diff)
    t = next(c for c in doc["classifiers"] if c["id"] == "ticket-changes")
    assert t["version"] == "2.0.0" and t["labels"] == {"ticket_changed": True}
    r = validate.Report()
    validate.check_classifiers(ROOT, r)
    assert r.errors == []


def test_validate_rejects_bad_manifests(tmp_path, monkeypatch):
    bad = DROPIN.replace('id = "ticket-changes"', 'id = "bad"')
    bad = bad.replace('label = "ticket_changed"', 'label = "nope"')
    bad += """
[[rules]]
id = "REQ-002"
label = "ticket_changed"
title = "bad example"
added = "^MUST"
examples.match = ["must"]

[labels.lvl]
type = "level"
levels = ["a", "b"]
description = "x"
default = "c"
"""
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "classifier.toml").write_text(bad)
    monkeypatch.setenv("ACR_CLASSIFIERS_DIRS", str(tmp_path))
    r = validate.Report()
    validate.check_classifiers(ROOT, r)
    joined = "\n".join(r.errors)
    assert "REQ-001: label nope is not declared" in joined
    assert "REQ-002: example should match: 'must'" in joined
    assert "label lvl: default 'c' is not a valid level" in joined
    assert "label lvl: missing on_failure" in joined


# --- CLI and bench ----------------------------------------------------------------------


def test_cli_run_writes_valid_labels(tmp_path, capsys):
    d = tmp_path / "c.diff"
    d.write_text(SOURCE)
    before, after = tmp_path / "b.xml", tmp_path / "a.xml"
    before.write_text('<coverage line-rate="0.9"/>')
    after.write_text('<coverage line-rate="0.8"/>')
    out = tmp_path / "labels.json"
    args = ["labels", "run", "--diff", str(d), "--coverage-before", str(before), "--coverage-after", str(after), "--out", str(out)]
    assert main(args) == 0
    doc = json.loads(out.read_text())
    assert schema.validate(doc, schema.load("labels")) == []
    assert doc["labels"]["coverage-change.coverage_dropped"] is True and doc["run"]["inputs"] == [
        "coverage_after",
        "coverage_before",
        "diff",
    ]


@pytest.mark.parametrize(
    "extra,msg",
    [
        (["--coverage-before", "x.xml"], "go together"),
        (["--only", "nope"], "unknown classifier"),
        (["--diff", "/no/such/file"], "cannot read input"),
    ],
)
def test_cli_run_bad_input_exits_2(extra, msg, tmp_path, capsys, monkeypatch):
    d = tmp_path / "c.diff"
    d.write_text(SOURCE)
    args = ["labels", "run", "--diff", str(d), *extra]
    assert main(args) == 2
    assert msg in capsys.readouterr().err


def test_cli_list(capsys):
    assert main(["labels", "list"]) == 0
    out = capsys.readouterr().out
    assert "db-changes" in out and "db_impact" in out


def test_bench_fixtures_pass_the_gate(tmp_path, capsys):
    assert main(["labels", "bench", "--gate", "--out", str(tmp_path / "b.json")]) == 0
    result = json.loads((tmp_path / "b.json").read_text())
    assert result["gate"]["passed"] and result["labels"]["db-changes.db_change"]["precision"] == 1.0


def test_bench_gate_fails_on_a_wrong_expectation(tmp_path):
    (tmp_path / "x.toml").write_text(f"diff = '''{MIGRATION}'''\n[expect]\n\"db-changes.db_impact\" = \"none\"\n")
    result = classifier_bench.run(tmp_path)
    assert not result["gate"]["passed"]
    assert any("expected 'none', got 'destructive'" in f for f in result["gate"]["failures"])
    assert any("needs a case expecting true and a case expecting false" in f for f in result["gate"]["failures"])


# --- renames and quoted paths -----------------------------------------------------------


def test_moving_a_migration_out_still_counts_as_a_migration_change():
    diff = (
        "diff --git a/db/migration/V1__init.sql b/archive/V1__init.sql\nsimilarity index 100%\n"
        "rename from db/migration/V1__init.sql\nrename to archive/V1__init.sql\n"
    )
    labels = _labels(diff)
    assert labels["db-changes.migration_changed"] is True and labels["db-changes.db_impact"] == "destructive"


def test_moving_code_into_docs_is_not_docs_only():
    diff = "diff --git a/src/app.py b/docs/app.md\nsimilarity index 100%\nrename from src/app.py\nrename to docs/app.md\n"
    labels = _labels(diff)
    assert labels["docs-changes.docs_changed"] is True and labels["docs-changes.docs_only"] is False


def test_rename_out_of_a_watched_place_makes_the_classifier_required():
    diff = "diff --git a/docs/tickets/T-1.md b/old/T-1.txt\nsimilarity index 100%\nrename from docs/tickets/T-1.md\nrename to old/T-1.txt\n"
    doc = clf.run_suite(diff)
    assert doc["labels"]["ticket-changes.ticket_changed"] is True


def test_git_quoted_paths_are_decoded():
    diff = (
        'diff --git "a/docs/caf\\303\\251.md" "b/docs/caf\\303\\251.md"\n'
        '--- "a/docs/caf\\303\\251.md"\n+++ "b/docs/caf\\303\\251.md"\n@@ -1 +1 @@\n-x\n+- [ ] new criterion\n'
        'diff --git "a/docs/a\\tb.md" "b/docs/x \\"y\\".md"\nsimilarity index 100%\n'
        'rename from "docs/a\\tb.md"\nrename to "docs/x \\"y\\".md"\n'
    )
    files = clf.parse_change(diff)
    assert [f.path for f in files] == ["docs/café.md", 'docs/x "y".md']
    assert files[1].old_path == "docs/a\tb.md" and files[1].status == "renamed"
    labels = _labels(diff)
    assert labels["ticket-changes.ticket_changed"] is True and labels["ticket-changes.acceptance_criteria_changed"] is True


def test_dropin_may_keep_the_rule_ids_of_the_builtin_it_replaces(tmp_path, monkeypatch):
    (tmp_path / "docs-changes").mkdir()
    (tmp_path / "docs-changes" / "classifier.toml").write_text((ROOT / "classifiers/docs-changes/classifier.toml").read_text())
    monkeypatch.setenv("ACR_CLASSIFIERS_DIRS", str(tmp_path))
    r = validate.Report()
    validate.check_classifiers(ROOT, r)
    assert r.errors == []
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "classifier.toml").write_text(
        DROPIN.replace('id = "ticket-changes"', 'id = "other"').replace("REQ-001", "DB-001")
    )
    r = validate.Report()
    validate.check_classifiers(ROOT, r)
    assert any("duplicate rule id DB-001" in e for e in r.errors)
