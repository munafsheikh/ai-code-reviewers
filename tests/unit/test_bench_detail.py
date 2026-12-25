"""Bench scoring must say which findings were unexpected and which expectations were missed."""

from orchestrator.evaluation import bench


def _f(path, line, rule=None, category="code-quality"):
    return {
        "location": {"path": path, "start_line": line},
        "rule_id": rule,
        "category": category,
        "severity": "major",
        "confidence": "medium",
        "source": "model",
        "model": "m",
        "title": "t",
    }


def test_score_detail_names_unexpected_and_missed():
    expected = [{"path": "a.py", "line": 10, "rule_id": "PY-003"}, {"path": "a.py", "line": 20, "rule_id": "PY-004"}]
    found = [_f("a.py", 11, "PY-003"), _f("b.py", 5, category="security")]
    d = bench.score_detail(found, expected)
    assert d["tp"] == 1
    assert d["unmatched"] == [
        {
            "path": "b.py",
            "line": 5,
            "rule_id": None,
            "category": "security",
            "severity": "major",
            "confidence": "medium",
            "source": "model",
            "model": "m",
            "title": "t",
        }
    ]
    assert d["missed"] == [{"path": "a.py", "line": 20, "rule_id": "PY-004"}]
    assert bench.score(found, expected) == {"tp": 1, "fp": 1, "fn": 1}


def test_markdown_lists_unexpected_findings():
    res = {
        "profile": "balanced",
        "metrics": {"precision": 0.5},
        "cases": [
            {
                "case": "c",
                "tp": 1,
                "fp": 1,
                "fn": 0,
                "gate": "block",
                "expected_gate": "block",
                "stability": 1.0,
                "unmatched": [bench._brief(_f("b.py", 5, category="security"))],
                "missed": [],
            }
        ],
    }
    assert "| c | unexpected | `b.py:5` | security | major | medium | m | t |" in bench.to_markdown(res)
