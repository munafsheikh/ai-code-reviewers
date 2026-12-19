"""Classifier stage -> classification file -> narrowed review, over the fake runtime."""

import json
import subprocess
import sys

from orchestrator import schema
from orchestrator.engine.classify import Classification, run_classify
from orchestrator.engine.review import run_review
from tests.conftest import ROOT, fixture_diff

DIFF = "java-leak-injection"
PATH = "src/main/java/app/UserDao.java"


def _labels(monkeypatch, *categories):
    text = json.dumps({"files": [{"path": PATH, "categories": list(categories), "reason": "test"}]})
    monkeypatch.setenv("FAKE_RESPONSE_TEXT", text)


def _review_prompts(record):
    rows = [json.loads(line) for line in record.read_text().splitlines()]
    return [r["body"]["prompt"] for r in rows if r["path"] == "/api/generate" and "Review focus areas" in r["body"]["prompt"]]


def test_classify_labels_files(runtime, monkeypatch):
    _labels(monkeypatch, "code-quality")
    doc = run_classify(fixture_diff(DIFF), "balanced")
    assert schema.validate(doc, schema.load("classification")) == []
    assert doc["status"] == "applied" and doc["run"]["model"] == "qwen2.5-coder-1.5b"
    assert doc["files"] == [{"path": PATH, "categories": ["code-quality"], "reason": "test"}]
    assert doc["categories"] == ["code-quality", "performance", "security"]


def test_runtime_down_fails_open(monkeypatch, fast_retry):
    monkeypatch.setenv("ACR_MODEL_HOST", "http://127.0.0.1:9")
    doc = run_classify(fixture_diff(DIFF), fast_retry)
    assert doc["status"] == "failed" and doc["files"][0]["categories"] == "all"
    assert "classifier_fail_open" in [e["action"] for e in doc["run"]["recovery_events"]]


def test_unparsable_output_fails_open(runtime):  # the fake answers with a findings object
    doc = run_classify(fixture_diff(DIFF), "balanced")
    assert doc["status"] == "failed" and doc["files"][0]["categories"] == "all"


def test_empty_diff_is_skipped():
    assert run_classify("", "balanced")["status"] == "skipped"


def test_classification_narrows_the_review_but_never_security_or_rules(runtime, monkeypatch, tmp_path):
    _labels(monkeypatch, "code-quality")
    doc = run_classify(fixture_diff(DIFF), "balanced")
    record = tmp_path / "wire.jsonl"
    monkeypatch.setenv("FAKE_RECORD_FILE", str(record))
    monkeypatch.delenv("FAKE_RESPONSE_TEXT")
    r = run_review(fixture_diff(DIFF), "balanced", classification=Classification.from_document(doc))
    (prompt,) = _review_prompts(record)
    assert "Skill `performance." not in prompt  # dropped by the classifier
    assert "Skill `security." in prompt and "Skill `code-quality." in prompt  # never_skip + labelled
    assert r["run"]["classification"]["status"] == "applied" and r["run"]["classification"]["dropped_pairs"] >= 1
    assert "INJ-001" in {f["rule_id"] for f in r["findings"]}  # rules are never filtered
    assert schema.validate(r, schema.load("review-result")) == []


def test_review_coverage_reports_what_the_models_saw(runtime, monkeypatch):
    _labels(monkeypatch)  # nothing to review
    doc = run_classify(fixture_diff(DIFF), "balanced")
    monkeypatch.delenv("FAKE_RESPONSE_TEXT")
    r = run_review(fixture_diff(DIFF), "balanced", classification=Classification.from_document(doc))
    (row,) = r["run"]["coverage"]["files"]
    assert "security" in row["categories"] and row["covered"]


def test_failed_classification_changes_nothing(runtime):
    plain = run_review(fixture_diff(DIFF), "balanced")
    failed = Classification("failed", ("security",), {PATH: set()})
    narrowed = run_review(fixture_diff(DIFF), "balanced", classification=failed)
    assert narrowed["run"]["calls"]["cached"] == 1  # byte-identical prompt: served from the cache
    assert plain["run"]["classification"] is None
    assert narrowed["run"]["classification"] == {"status": "failed", "source": None, "never_skip": ["security"], "dropped_pairs": 0}
    assert [f["rule_id"] for f in plain["findings"]] == [f["rule_id"] for f in narrowed["findings"]]


def _acr(*args, stdin="", env=None):
    return subprocess.run([sys.executable, "-m", "orchestrator", *args], input=stdin, capture_output=True, text=True, cwd=ROOT, env=env)


def test_cli_stages_hand_over_a_file(runtime, monkeypatch, tmp_path):
    import os

    _labels(monkeypatch, "code-quality")
    out = tmp_path / "classification.json"
    c = _acr("classify", "--out", str(out), stdin=fixture_diff(DIFF), env=os.environ.copy())
    assert c.returncode == 0, c.stderr
    assert json.loads(out.read_text())["status"] == "applied"
    r = _acr("review", "--classification", str(out), "--format", "json", stdin=fixture_diff(DIFF), env=os.environ.copy())
    assert r.returncode == 1, r.stderr  # INJ-001 still blocks
    assert json.loads(r.stdout)["run"]["classification"]["source"] == str(out)


def test_cli_refuses_an_invalid_classification(tmp_path):
    import os

    bad = tmp_path / "bad.json"
    bad.write_text('{"schema": "nope"}')
    r = _acr("review", "--classification", str(bad), stdin=fixture_diff(DIFF), env=os.environ.copy())
    assert r.returncode == 2 and "invalid classification" in r.stderr


def test_files_with_different_labels_never_share_a_request(runtime, monkeypatch, tmp_path):
    one = fixture_diff("python-unsafe")
    two = one.replace("svc/jobs.py", "svc/other.py")
    labels = {"files": [{"path": "svc/jobs.py", "categories": ["performance"]}, {"path": "svc/other.py", "categories": []}]}
    monkeypatch.setenv("FAKE_RESPONSE_TEXT", json.dumps(labels))
    doc = run_classify(one + two, "balanced")
    assert doc["status"] == "applied"
    record = tmp_path / "wire.jsonl"
    monkeypatch.setenv("FAKE_RECORD_FILE", str(record))
    monkeypatch.delenv("FAKE_RESPONSE_TEXT")
    run_review(one + two, "balanced", classification=Classification.from_document(doc))
    prompts = {("svc/jobs.py" in p, "svc/other.py" in p): p for p in _review_prompts(record)}
    assert set(prompts) == {(True, False), (False, True)}  # one request per label set
    jobs, other = prompts[(True, False)], prompts[(False, True)]
    assert "Skill `performance." in jobs and "Skill `security." in jobs and "Skill `code-quality." not in jobs
    assert "Skill `security." in other and "Skill `performance." not in other
