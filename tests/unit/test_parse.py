import json

import pytest

from orchestrator import config as cfg
from orchestrator.engine import diff, parse

D = diff.parse('--- a/A.java\n+++ b/A.java\n@@ -1,1 +1,3 @@\n x\n+String q = "SELECT" + id;\n+foo();\n')
SKILLS = [cfg.load_skills()["security.injection"], cfg.load_skills()["code-quality.error-handling"]]


def _f(**kw):
    base = {
        "path": "A.java",
        "line": 2,
        "severity": "critical",
        "title": "SQL injection",
        "explanation": "x",
        "evidence": "q",
        "remediation": "bind",
        "confidence": "high",
    }
    return {**base, **kw}


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"findings": [_f()]}),
        "Sure! Here you go:\n```json\n" + json.dumps({"findings": [_f()]}) + "\n```",
        "prefix " + json.dumps([_f()]) + " suffix",
    ],
)
def test_extracts_json_in_common_shapes(text):
    found, stats = parse.to_findings(text, SKILLS, D, "m")
    assert len(found) == 1 and stats["accepted"] == 1
    assert found[0].source == "model" and found[0].kind == "hypothesis"
    assert found[0].skill == "security.injection"  # inferred from title


def test_hallucinated_file_is_discarded():
    found, stats = parse.to_findings(json.dumps({"findings": [_f(path="Nope.java")]}), SKILLS, D, "m")
    assert found == [] and stats["discarded"] == 1


def test_quoted_evidence_moves_the_finding_to_the_line_it_quotes():
    (f,), stats = parse.to_findings(json.dumps({"findings": [_f(line=99, evidence='String q = "SELECT" + id;')]}), SKILLS, D, "m")
    assert f.location.start_line == 2 and f.location.verified is True and f.confidence == "high"
    assert stats["unverified_location"] == 0


def test_evidence_that_is_not_in_the_changed_code_is_discarded():
    found, stats = parse.to_findings(json.dumps({"findings": [_f(evidence="stmt.executeQuery(sql + name)")]}), SKILLS, D, "m")
    assert found == [] and stats["discard_reasons"] == {"evidence_not_in_diff": 1}


def test_without_evidence_the_cited_line_must_be_changed_code():
    d = diff.parse("--- a/A.java\n+++ b/A.java\n@@ -1,1 +1,3 @@\n x\n+\n+foo();\n")
    items = [_f(line=2, evidence=""), _f(line=1, evidence="q"), _f(line=3, evidence="")]
    found, stats = parse.to_findings(json.dumps({"findings": items}), SKILLS, d, "m")
    assert [f.location.start_line for f in found] == [3]
    assert stats["discard_reasons"] == {"blank_line": 1, "line_not_changed": 1}


def test_quote_style_and_ellipsis_do_not_defeat_grounding():
    (f,), _ = parse.to_findings(json.dumps({"findings": [_f(line=3, evidence="+String q = 'SELECT' + id...")]}), SKILLS, D, "m")
    assert f.location.start_line == 2


def test_severity_aliases_and_invalid_items():
    items = [_f(severity="HIGH"), _f(severity="bogus"), _f(title=""), "not a dict"]
    found, stats = parse.to_findings(json.dumps({"findings": items}), SKILLS, D, "m")
    assert [f.severity for f in found] == ["major"] and stats["discarded"] == 3


def test_unparseable_output_yields_no_findings_and_records_error():
    found, stats = parse.to_findings("I refuse.", SKILLS, D, "m")
    assert found == [] and stats["parse_error"]


@pytest.mark.parametrize(
    "text,sev",
    [
        ("SEVERITY: NONE", "NONE"),
        ("SEVERITY: MINOR", "MINOR"),
        ("SEVERITY: BLOCK", "BLOCK"),
        ("severity: block", "BLOCK"),
        ("  SEVERITY: **BLOCK**", "BLOCK"),
        ("no header", "NONE"),
        ("SEVERITY: HIGH", "NONE"),
        ("SEVERITY: MINOR\nSEVERITY: BLOCK", "MINOR"),
    ],
)
def test_legacy_severity_matches_reviewgate(text, sev):
    assert parse.legacy_severity(text) == sev


def test_discard_reasons_are_counted_and_sampled():
    items = [_f(path="Nope.java", title="ghost"), _f(path=""), _f(severity="bogus"), _f(title=""), "x"]
    found, stats = parse.to_findings(json.dumps({"findings": items}), SKILLS, D, "m")
    assert found == [] and stats["discarded"] == 5
    assert stats["discard_reasons"] == {
        "path_not_in_diff": 1,
        "missing_path": 1,
        "invalid_severity": 1,
        "missing_title": 1,
        "not_an_object": 1,
    }
    assert len(stats["discarded_samples"]) == 3
    assert stats["discarded_samples"][0] == {"reason": "path_not_in_diff", "path": "Nope.java", "title": "ghost"}


def test_discard_samples_are_truncated():
    _, stats = parse.to_findings(json.dumps({"findings": [_f(path="p" * 999, title="t" * 999)]}), SKILLS, D, "m")
    s = stats["discarded_samples"][0]
    assert len(s["path"]) == 200 and len(s["title"]) == 120
