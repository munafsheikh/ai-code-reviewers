"""A model finding next to a rule finding corroborates it instead of being reported twice."""

from orchestrator.contracts import Finding, Location
from orchestrator.engine.review import merge
from orchestrator.recovery.retry import CircuitBreaker


def _f(line, source, category="security", rule_id="SEC-004", path="A.java"):
    return Finding(
        rule_id=rule_id if source == "rule" else "model.lang.java.core",
        skill="s",
        title="t",
        severity="major",
        category=category,
        location=Location(path, line, line),
        explanation="e",
        evidence="",
        remediation="r",
        confidence="high",
        kind="verified" if source == "rule" else "hypothesis",
        source=source,
        model=None if source == "rule" else "m",
    )


def test_model_finding_a_line_off_a_rule_finding_corroborates_it():
    rule = _f(7, "rule")
    out = merge([_f(8, "model", category="code-quality"), rule])
    assert out == [rule] and rule.corroborated_by == ["m:model.lang.java.core"]


def test_model_finding_away_from_rules_or_in_another_file_is_kept():
    out = merge([_f(7, "rule"), _f(9, "model"), _f(7, "model", path="B.java")])
    assert len(out) == 3


def test_breaker_reset_forgets_open_circuits():
    cb = CircuitBreaker.for_key("http://x", 1, 60)
    cb.failure()
    assert cb.state == "open"
    CircuitBreaker.reset_all()
    assert CircuitBreaker.for_key("http://x", 1, 60).state == "closed"
