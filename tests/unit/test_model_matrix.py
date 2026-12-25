"""The model-matrix planner must work without git (it runs in a slim Python container)."""

import importlib.util
import json
from pathlib import Path

from tests.conftest import set_pins

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("model_matrix", ROOT / "infrastructure/scripts/model_matrix.py")
mm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mm)


def test_changed_selection_uses_file_list_and_disk_budget(tmp_path, capsys, monkeypatch):
    changed = tmp_path / "changed.txt"
    changed.write_text("models/registry/qwen2.5-coder-0.5b.toml\nmodels/registry/qwen3-coder-30b-a3b.toml\nREADME.md\n")
    monkeypatch.setenv("PATH", "")  # no git available
    assert mm.plan(["--select", "changed", "--changed-files", str(changed), "--max-disk-mb", "6000"]) == 0
    out = capsys.readouterr()
    assert [r["id"] for r in json.loads(out.out)] == ["qwen2.5-coder-0.5b"]
    assert "qwen3-coder-30b-a3b" in out.err  # skipped, and says why


def test_small_selection_and_report(tmp_path, capsys):
    assert mm.plan(["--select", "small"]) == 0
    ids = {r["id"] for r in json.loads(capsys.readouterr().out)}
    assert "qwen2.5-coder-1.5b" in ids and "qwen3-coder-30b-a3b" not in ids
    run = tmp_path / "qwen2.5-coder-0.5b"
    run.mkdir()
    (run / "result.json").write_text(
        json.dumps(
            {
                "id": "qwen2.5-coder-0.5b",
                "ref": "qwen2.5-coder:0.5b",
                "pulled": True,
                "digest": "abc",
                "bench": {"metrics": {"precision": 0.9}, "cases": []},
            }
        )
    )
    assert mm.report(str(tmp_path)) == 0
    assert "| `qwen2.5-coder-0.5b` |" in capsys.readouterr().out


def test_plan_carries_ram_and_pin_records_full_digests_only(tmp_path, capsys):
    assert mm.plan(["--select", "qwen3-coder-30b-a3b", "--max-disk-mb", "30000"]) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["min_ram_mb"] == 20480 and row["disk_mb"] == 19000
    reg = tmp_path / "registry"
    reg.mkdir()
    for i in ("qwen2.5-coder-0.5b", "qwen2.5-coder-1.5b"):
        (reg / f"{i}.toml").write_text((ROOT / "models/registry" / f"{i}.toml").read_text())
    set_pins(reg)
    res = tmp_path / "results"
    full = "b" * 64
    for i, ref, digest in (
        ("qwen2.5-coder-0.5b", "qwen2.5-coder:0.5b", full),
        ("qwen2.5-coder-1.5b", "qwen2.5-coder:1.5b", "abc123abc123"),
    ):
        (res / i).mkdir(parents=True)
        (res / i / "result.json").write_text(json.dumps({"id": i, "ref": ref, "pulled": True, "digest": digest, "bench": None}))
    assert mm.pin(str(res), str(reg)) == 1  # the truncated digest is refused
    assert f'digest = "sha256:{full}"\n' in (reg / "qwen2.5-coder-0.5b.toml").read_text()
    assert 'digest = ""' in (reg / "qwen2.5-coder-1.5b.toml").read_text()
    before = (reg / "qwen2.5-coder-0.5b.toml").read_text()
    assert mm.pin(str(res), str(reg)) == 1  # re-run: still refuses the short digest
    assert (reg / "qwen2.5-coder-0.5b.toml").read_text() == before  # and never rewrites an existing pin
    (res / "qwen2.5-coder-0.5b" / "result.json").write_text(
        json.dumps({"id": "qwen2.5-coder-0.5b", "ref": "qwen2.5-coder:0.5b", "pulled": True, "digest": "c" * 64, "bench": None})
    )
    assert mm.pin(str(res), str(reg)) == 1  # a different digest for a pinned model is an error
    assert (reg / "qwen2.5-coder-0.5b.toml").read_text() == before


def _result(tmp_path, mid, cases):
    run = tmp_path / mid
    run.mkdir()
    bench = {"metrics": {"precision": 1.0, "recall": 1.0}, "cases": cases}
    (run / "result.json").write_text(json.dumps({"id": mid, "ref": mid, "pulled": True, "digest": "e" * 64, "bench": bench}))


def test_report_fails_a_model_degraded_on_every_case(tmp_path, capsys):
    _result(tmp_path, "qwen2.5-coder-14b", [{"case": "a", "degraded": True}, {"case": "b", "degraded": True}])
    assert mm.report(str(tmp_path)) == 1
    out = capsys.readouterr().out
    assert "MODEL FAILED" in out and "| 1.0 |" not in out.split("qwen2.5-coder-14b")[1].splitlines()[0]


def test_report_lists_each_unexpected_and_missed_finding(tmp_path, capsys):
    fp = {
        "path": "svc/a.py",
        "line": 7,
        "rule_id": None,
        "category": "security",
        "severity": "major",
        "confidence": "medium",
        "title": "SQL built by concat",
    }
    miss = {"path": "svc/b.py", "line": 3, "rule_id": "PY-003"}
    _result(tmp_path, "qwen2.5-coder-1.5b", [{"case": "py", "degraded": False, "unmatched": [fp], "missed": [miss]}])
    assert mm.report(str(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "| py | unexpected | `svc/a.py:7` | security | major | medium | SQL built by concat |" in out
    assert "| py | missed | `svc/b.py:3` | PY-003 |" in out


def test_report_marks_latency_measured_with_swap(tmp_path, capsys):
    run = tmp_path / "gemma4-26b"
    run.mkdir()
    bench = {"metrics": {"precision": 1.0, "latency_ms_p50": 900.0}, "cases": []}
    (run / "result.json").write_text(
        json.dumps({"id": "gemma4-26b", "ref": "gemma4:26b", "pulled": True, "digest": "d" * 64, "bench": bench, "swap_mb": 8800})
    )
    assert mm.report(str(tmp_path)) == 0
    assert "| 900.0 (swap) |" in capsys.readouterr().out
