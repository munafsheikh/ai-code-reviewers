"""Fixtures for the change classifier suite: every expectation must hold.

A case is ``benchmarks/classifiers/<name>.toml``: a ``diff``, optional ``coverage_before`` and
``coverage_after`` report texts, optional ``only`` ids, and ``[expect]`` mapping flat labels
(``db-changes.db_impact``) to values. The gate also requires every bool label in the suite to be
expected both true and false somewhere, so precision and recall are both measured.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestrator import config as cfg
from orchestrator.engine import classifiers as clf


def default_dir() -> Path:
    return cfg.home() / "benchmarks" / "classifiers"


def run(cases_dir: Path | None = None) -> dict[str, Any]:
    cases_dir = cases_dir or default_dir()
    suite = clf.load()
    cases, failures = [], []
    seen: dict[str, set] = {}
    stats: dict[str, dict[str, int]] = {}
    for path in sorted(cases_dir.glob("*.toml")):
        d = cfg.load_toml(path)
        inputs = {k: d[k] for k in ("coverage_before", "coverage_after") if k in d}
        doc = clf.run_suite(d["diff"], inputs, only=d.get("only"))
        got = doc["labels"]
        misses = []
        for label, want in d.get("expect", {}).items():
            have = got.get(label, "<absent>")
            seen.setdefault(label, set()).add(repr(want))
            s = stats.setdefault(label, {"tp": 0, "fp": 0, "fn": 0, "tn": 0, "ok": 0, "total": 0})
            s["total"] += 1
            s["ok"] += have == want
            if isinstance(want, bool) and isinstance(have, bool):
                s["tp" if want and have else "fn" if want else "fp" if have else "tn"] += 1
            if have != want:
                misses.append(f"{path.stem}: {label} expected {want!r}, got {have!r}")
        failures += misses
        cases.append({"case": path.stem, "expectations": len(d.get("expect", {})), "misses": misses})
    if not cases:
        failures.append(f"no cases in {cases_dir}")
    for c in suite.values():
        for name, spec in c.labels.items():
            if spec["type"] != "bool":
                continue
            flat = f"{c.id}.{name}"
            if not {"True", "False"} <= seen.get(flat, set()):
                failures.append(f"{flat}: needs a case expecting true and a case expecting false")
    labels = {}
    for label, s in sorted(stats.items()):
        p = s["tp"] / (s["tp"] + s["fp"]) if s["tp"] + s["fp"] else None
        r = s["tp"] / (s["tp"] + s["fn"]) if s["tp"] + s["fn"] else None
        labels[label] = {**s, "accuracy": s["ok"] / s["total"], "precision": p, "recall": r}
    return {"cases": cases, "labels": labels, "gate": {"passed": not failures, "failures": failures}}


def summary(result: dict[str, Any]) -> str:
    n = sum(c["expectations"] for c in result["cases"])
    missed = sum(len(c["misses"]) for c in result["cases"])
    verdict = "PASS" if result["gate"]["passed"] else "FAIL"
    cases, labels = len(result["cases"]), len(result["labels"])
    return f"classifier bench: {cases} cases, {n} expectations, {missed} missed, {labels} labels measured — {verdict}"
