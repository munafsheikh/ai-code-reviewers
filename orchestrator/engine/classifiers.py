"""Change classifier suite: drop-in stages that label a change (docs, tickets, DB, coverage, ...).

Each classifier is declared in ``classifiers/<id>/classifier.toml``. Rules run first and are
deterministic; an optional engine adds what a rule cannot express (coverage deltas, selection).
Every label declares the value it takes when its classifier fails, so a failure always errs
towards more scrutiny ("treat as DB change", "coverage unknown"), never towards less.

The suite writes ``acr.labels/v1``. It never calls a model and never blocks: a broken classifier
records ``failed`` and its failure values, and the run goes on.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator import __version__
from orchestrator import config as cfg

SCHEMA_ID = "acr.labels/v1"
INTERFACE = "acr.classifier/v1"
SELECTOR = "selector"
DEFAULT_EXTRA = "/etc/acr/classifiers.d"
MAX_REPORT_BYTES = 64 * 1024 * 1024
EVIDENCE_PER_LABEL = 5
EXCERPT = 120


# --------------------------------------------------------------------------- change model


@dataclass
class ChangedFile:
    path: str
    status: str = "modified"  # added | modified | deleted | renamed
    old_path: str | None = None
    added: list[tuple[int, str]] = field(default_factory=list)
    removed: list[tuple[int, str]] = field(default_factory=list)
    binary: bool = False


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def parse_change(diff: str) -> list[ChangedFile]:
    """Unified diff -> files, keeping deletions, renames and removed lines (the review parser drops them)."""
    files: list[ChangedFile] = []
    cur: ChangedFile | None = None
    in_hunk = False
    old_n = new_n = 0
    lines = diff.splitlines()
    git_mode = any(ln.startswith("diff --git ") for ln in lines)
    i = 0
    while i < len(lines):
        line = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if line.startswith("diff --git "):
            old, new = _git_header_paths(line[len("diff --git ") :])
            cur = ChangedFile(path=new or "", old_path=old)
            files.append(cur)
            in_hunk = False
        elif line.startswith("--- ") and nxt.startswith("+++ ") and not (git_mode and in_hunk):
            # In a git diff every file opens with `diff --git`; in a plain diff a header pair opens one.
            src, dst = _header_path(line[4:]), _header_path(nxt[4:])
            if cur is None or (in_hunk and not git_mode):
                cur = ChangedFile(path="")
                files.append(cur)
            if dst is None:
                cur.status, cur.path = "deleted", src or cur.path
            elif src is None:
                cur.status, cur.path = "added", dst
            else:
                cur.path = dst
                cur.old_path = src
            in_hunk = False
            i += 2
            continue
        elif cur is not None and not in_hunk:
            if line.startswith("new file mode"):
                cur.status = "added"
            elif line.startswith("deleted file mode"):
                cur.status = "deleted"
            elif line.startswith("rename to "):
                cur.status, cur.path = "renamed", _unquote(line[len("rename to ") :])
            elif line.startswith("rename from "):
                cur.old_path = _unquote(line[len("rename from ") :])
            elif line.startswith("Binary files") or line.startswith("GIT binary patch"):
                cur.binary = True
        if cur is not None:
            m = _HUNK.match(line)
            if m:
                in_hunk = True
                old_n, new_n = int(m.group(1)), int(m.group(2))
            elif in_hunk and line.startswith("+"):
                cur.added.append((new_n, line[1:]))
                new_n += 1
            elif in_hunk and line.startswith("-"):
                cur.removed.append((old_n, line[1:]))
                old_n += 1
            elif in_hunk and (line.startswith(" ") or line == ""):
                old_n, new_n = old_n + 1, new_n + 1
        i += 1
    for f in files:
        if f.status == "modified" and f.old_path and f.old_path != f.path:
            f.status = "renamed"
        if f.status == "deleted" and f.old_path and not f.path:
            f.path = f.old_path
    return [f for f in files if f.path]


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(p: str) -> str:
    """Decode a C-quoted git path (\"docs/caf\\303\\251.md\") to text; other paths pass through."""
    if len(p) < 2 or not (p.startswith('"') and p.endswith('"')):
        return p
    body, out, i = p[1:-1], bytearray(), 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in "01234567" and re.match(r"[0-7]{3}", body[i + 1 : i + 4]):
                out.append(int(body[i + 1 : i + 4], 8))
                i += 4
                continue
            out += bytes([_C_ESCAPES[nxt]]) if nxt in _C_ESCAPES else nxt.encode("utf-8")
            i += 2
            continue
        out += ch.encode("utf-8")
        i += 1
    return out.decode("utf-8", errors="replace")


def _strip_side(p: str) -> str:
    return p[2:] if p.startswith(("a/", "b/")) else p


def _git_header_paths(rest: str) -> tuple[str | None, str | None]:
    """Old and new path from the tail of a `diff --git` line, quoted or not."""
    tokens = re.findall(r'"(?:[^"\\]|\\.)*"', rest)
    if len(tokens) == 2:
        return _strip_side(_unquote(tokens[0])), _strip_side(_unquote(tokens[1]))
    m = re.match(r"a/(.+?) b/(.+)$", rest)
    return (m.group(1), m.group(2)) if m else (None, None)


def _header_path(raw: str) -> str | None:
    p = raw.strip()
    p = _unquote(p) if p.startswith('"') else p.split("\t")[0].strip()
    if p == "/dev/null":
        return None
    return _strip_side(p)


def _sides(f: ChangedFile) -> list[str]:
    """Paths a file is known by: a rename counts at both ends, so moving a file out of a watched place still shows."""
    return [f.path] + ([f.old_path] if f.old_path and f.old_path != f.path else [])


def glob_hit(path: str, globs: list[str]) -> bool:
    """fnmatch on the full path or the file name; ``**/x`` also matches ``x`` at the root."""
    name = PurePosixPath(path).name
    for g in globs:
        if fnmatch(path, g) or fnmatch(name, g) or (g.startswith("**/") and fnmatch(path, g[3:])):
            return True
    return False


# --------------------------------------------------------------------------- registry


@dataclass
class Classifier:
    id: str
    version: str
    description: str
    decided_by: str
    inputs: list[str]
    labels: dict[str, dict[str, Any]]
    rules: list[dict[str, Any]]
    engine: str | None
    when: dict[str, Any]
    params: dict[str, Any]
    path: Path

    def defaults(self) -> dict[str, Any]:
        return {k: v.get("default") for k, v in self.labels.items()}

    def failure_values(self) -> dict[str, Any]:
        return {k: v.get("on_failure") for k, v in self.labels.items()}


def classifier_dirs(root: Path | None = None) -> list[Path]:
    """Built-ins, then $ACR_CLASSIFIERS_DIRS (os.pathsep list), then /etc/acr/classifiers.d. Later ids win."""
    root = root or cfg.home()
    extra = [Path(x) for x in os.environ.get("ACR_CLASSIFIERS_DIRS", "").split(os.pathsep) if x.strip()]
    if Path(DEFAULT_EXTRA).is_dir():
        extra.append(Path(DEFAULT_EXTRA))
    seen, out = set(), []
    for d in [root / "classifiers", *extra]:
        if d.is_dir() and d.resolve() not in seen:
            seen.add(d.resolve())
            out.append(d)
    return out


def manifests(root: Path | None = None) -> list[Path]:
    return [mf for d in classifier_dirs(root) for mf in sorted(d.rglob("classifier.toml"))]


def load(root: Path | None = None) -> dict[str, Classifier]:
    out: dict[str, Classifier] = {}
    for mf in manifests(root):
        d = cfg.load_toml(mf)
        out[d["id"]] = Classifier(
            id=d["id"],
            version=d["version"],
            description=d.get("description", ""),
            decided_by=d.get("decided_by", "rules"),
            inputs=d.get("inputs", ["diff"]),
            labels=d.get("labels", {}),
            rules=d.get("rules", []),
            engine=d.get("engine"),
            when=d.get("when", {}),
            params=d.get("params", {}),
            path=mf.parent,
        )
    return out


# --------------------------------------------------------------------------- rules


def _rx(pattern: str | None) -> re.Pattern | None:
    return re.compile(pattern) if pattern else None


def line_hits(rule: dict[str, Any], f: ChangedFile) -> list[tuple[int, str]]:
    """Lines of ``f`` that the rule's ``added``/``removed``/``lines`` patterns hit, minus ``unless``."""
    unless = _rx(rule.get("unless"))
    hits: list[tuple[int, str]] = []
    for key, pool in (("added", f.added), ("removed", f.removed), ("lines", f.added + f.removed)):
        rx = _rx(rule.get(key))
        if rx:
            hits += [(n, t) for n, t in pool if rx.search(t) and not (unless and unless.search(t))]
    return hits


def _path_qualifies(rule: dict[str, Any], path: str) -> bool:
    if rule.get("exclude") and glob_hit(path, rule["exclude"]):
        return False
    return glob_hit(path, rule.get("paths", ["*"]))


def _file_qualifies(rule: dict[str, Any], f: ChangedFile) -> bool:
    """Either end of a rename qualifies; for all-files scope, both ends must (moving code into docs/ is not docs-only)."""
    if rule.get("status") and f.status not in rule["status"]:
        return False
    hits = [_path_qualifies(rule, p) for p in _sides(f)]
    return all(hits) if rule.get("scope") == "all-files" else any(hits)


def _has_line_pattern(rule: dict[str, Any]) -> bool:
    return any(rule.get(k) for k in ("added", "removed", "lines"))


def evaluate_rule(rule: dict[str, Any], files: list[ChangedFile]) -> list[dict[str, Any]]:
    """Evidence items for every place the rule fires; empty if it does not fire."""
    scoped = [f for f in files if _file_qualifies(rule, f)]
    if rule.get("scope") == "all-files":
        if not files or len(scoped) != len(files):
            return []
        return [{"path": f.path, "line": None, "detail": f"{f.status}"} for f in scoped]
    out: list[dict[str, Any]] = []
    for f in scoped:
        if not _has_line_pattern(rule):
            out.append({"path": f.path, "line": None, "detail": f.status})
            continue
        for n, t in line_hits(rule, f):
            out.append({"path": f.path, "line": n, "detail": t.strip()[:EXCERPT]})
    return out


def _combine(spec: dict[str, Any], current: Any, value: Any) -> Any:
    if spec["type"] == "level":
        levels = spec["levels"]
        return value if levels.index(value) > levels.index(current) else current
    return value


def apply_rules(c: Classifier, files: list[ChangedFile]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    labels = c.defaults()
    evidence: list[dict[str, Any]] = []
    per_label: dict[str, int] = {}
    for rule in c.rules:
        hits = evaluate_rule(rule, files)
        if not hits:
            continue
        name = rule["label"]
        labels[name] = _combine(c.labels[name], labels[name], rule.get("value", True))
        for h in hits:
            if per_label.get(name, 0) >= EVIDENCE_PER_LABEL:
                break
            per_label[name] = per_label.get(name, 0) + 1
            evidence.append({"label": name, "rule": rule["id"], **h})
    return labels, evidence


# --------------------------------------------------------------------------- engines


class InputMissing(Exception):
    """An engine's optional input was not given: labels it could not compute take their failure values."""

    def __init__(self, message: str, partial: dict[str, Any] | None = None, evidence: list | None = None):
        super().__init__(message)
        self.partial = partial or {}
        self.evidence = evidence or []


def _xml_attrs(raw: str) -> dict[str, str]:
    return dict(re.findall(r'([\w:-]+)\s*=\s*"([^"]*)"', raw))


def coverage_percent(text: str) -> float:
    """Line coverage (0-100) from Cobertura or JaCoCo XML, LCOV, coverage.py JSON or istanbul json-summary."""
    if len(text) > MAX_REPORT_BYTES:
        raise ValueError("coverage report too large")
    s = text.lstrip()
    if s.startswith("{"):
        d = json.loads(s)
        if "totals" in d and "percent_covered" in d["totals"]:
            return float(d["totals"]["percent_covered"])
        if "total" in d and "lines" in d["total"]:
            return float(d["total"]["lines"]["pct"])
        raise ValueError("unrecognised JSON coverage report")
    if s.startswith("<"):
        # Read the few attributes needed with regexes: no XML parser, so no entity or DTD tricks.
        if "<!ENTITY" in s:
            raise ValueError("XML coverage report declares entities; refused")
        root = re.search(r"<(coverage|report)\b([^>]*)>", s)
        if root and root.group(1) == "coverage":
            rate = _xml_attrs(root.group(2)).get("line-rate")
            if rate is not None:
                return float(rate) * 100
        if root and root.group(1) == "report":
            # JaCoCo writes the report-wide counters last.
            lines = [a for a in map(_xml_attrs, re.findall(r"<counter\b([^>]*)>", s)) if a.get("type") == "LINE"]
            if lines:
                covered, missed = int(lines[-1].get("covered", 0)), int(lines[-1].get("missed", 0))
                return 100.0 * covered / (covered + missed) if covered + missed else 100.0
        raise ValueError("unrecognised XML coverage report")
    lf = lh = 0
    seen = False
    for line in s.splitlines():
        if line.startswith("LF:"):
            lf, seen = lf + int(line[3:]), True
        elif line.startswith("LH:"):
            lh += int(line[3:])
    if not seen:
        raise ValueError("unrecognised coverage report")
    return 100.0 * lh / lf if lf else 100.0


def engine_coverage_delta(c: Classifier, files: list[ChangedFile], inputs: dict[str, str]) -> tuple[dict[str, Any], list]:
    """Untested source changes from the diff; the line-coverage delta from two reports when given."""
    source = [f.path for f in files if glob_hit(f.path, c.params["source_globs"]) and not glob_hit(f.path, c.params["test_globs"])]
    tests = [f.path for f in files if glob_hit(f.path, c.params["test_globs"])]
    partial = {"source_without_tests": bool(source) and not tests}
    ev = (
        [
            {"label": "source_without_tests", "rule": "engine", "path": p, "line": None, "detail": "source changed, no test changed"}
            for p in source[:EVIDENCE_PER_LABEL]
        ]
        if partial["source_without_tests"]
        else []
    )
    before, after = inputs.get("coverage_before"), inputs.get("coverage_after")
    if before is None or after is None:
        raise InputMissing("coverage reports not given (--coverage-before and --coverage-after)", partial, ev)
    b, a = round(coverage_percent(before), 2), round(coverage_percent(after), 2)
    delta = round(a - b, 2)
    tolerance = float(c.params.get("tolerance", 0.0))
    labels = {**partial, "coverage_before": b, "coverage_after": a, "coverage_delta": delta, "coverage_dropped": delta < -tolerance}
    ev.append({"label": "coverage_dropped", "rule": "engine", "path": None, "line": None, "detail": f"{b}% -> {a}% ({delta:+})"})
    return labels, ev


ENGINES = {"coverage-delta": engine_coverage_delta}
ENGINE_NAMES = (*ENGINES, "selector")


# --------------------------------------------------------------------------- selector + runner


INPUT_KEYS = {"coverage": ("coverage_before", "coverage_after")}


def select(suite: dict[str, Classifier], files: list[ChangedFile], inputs: dict[str, str] | None = None) -> dict[str, str]:
    """Classifier id -> reason it is required: no ``when.paths``, a matching file, or an optional input it reads was given."""
    inputs = inputs or {}
    required: dict[str, str] = {}
    always = set(suite[SELECTOR].params.get("always", [])) if SELECTOR in suite else set()
    for cid, c in suite.items():
        if cid == SELECTOR:
            continue
        globs = c.when.get("paths")
        if cid in always or not globs:
            required[cid] = "always required"
            continue
        hit = next((p for f in files for p in _sides(f) if glob_hit(p, globs)), None)
        given = next((i for i in c.inputs if any(k in inputs for k in INPUT_KEYS.get(i, ()))), None)
        if hit:
            required[cid] = f"{hit} matches when.paths"
        elif given:
            required[cid] = f"{given} input given"
    return required


def _run_one(c: Classifier, files: list[ChangedFile], inputs: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {"id": c.id, "version": c.version, "status": "ok", "decided_by": c.decided_by, "detail": None}
    try:
        labels, evidence = apply_rules(c, files)
        if c.engine in ENGINES:
            engine_labels = {k for k in c.labels if k not in {r["label"] for r in c.rules}}
            try:
                got, ev = ENGINES[c.engine](c, files, inputs)
                labels.update(got)
                evidence += ev
            except InputMissing as e:
                missing = sorted(engine_labels - set(e.partial))
                labels.update({**{k: c.labels[k].get("on_failure") for k in missing}, **e.partial})
                evidence += e.evidence
                out["detail"] = f"{e}: {', '.join(missing)} take their failure values"
    except Exception as e:  # noqa: BLE001 - a broken classifier must not stop the suite
        return {
            **out,
            "status": "failed",
            "decided_by": "fallback",
            "detail": f"{type(e).__name__}: {e}",
            "labels": c.failure_values(),
            "evidence": [],
        }
    return {**out, "labels": labels, "evidence": evidence}


def run_suite(
    diff_text: str,
    inputs: dict[str, str] | None = None,
    only: list[str] | None = None,
    root: Path | None = None,
    audit=None,
) -> dict[str, Any]:
    """Run the suite over a change. Always returns an ``acr.labels/v1`` document."""
    t0 = time.monotonic()
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    inputs = inputs or {}
    suite = load(root)
    files = parse_change(diff_text)
    if only:
        unknown = sorted(set(only) - set(suite))
        if unknown:
            raise ValueError(f"unknown classifier(s): {', '.join(unknown)}")
        selector = {"status": "explicit", "detail": "--only", "required": {cid: "named by --only" for cid in only}}
    else:
        try:
            selector = {"status": "applied", "detail": None, "required": select(suite, files, inputs)}
        except Exception as e:  # noqa: BLE001 - fail open: run everything
            selector = {
                "status": "failed",
                "detail": f"{type(e).__name__}: {e}; running every classifier",
                "required": {cid: "selector failed: run all" for cid in suite if cid != SELECTOR},
            }
            if audit:
                audit.event("classifier_selector_fail_open", error=str(e))
    results = []
    for cid, c in sorted(suite.items()):
        if cid == SELECTOR:
            continue
        if cid not in selector["required"]:
            results.append(
                {
                    "id": cid,
                    "version": c.version,
                    "status": "not_required",
                    "decided_by": "selector",
                    "detail": "no changed file matches when.paths",
                    "labels": c.defaults(),
                    "evidence": [],
                }
            )
            continue
        r = _run_one(c, files, inputs)
        if r["status"] == "failed" and audit:
            audit.event("classifier_fail_safe", classifier=cid, error=r["detail"])
        results.append(r)
    flat = {f"{r['id']}.{k}": v for r in results for k, v in r["labels"].items()}
    return {
        "schema": SCHEMA_ID,
        "tool": {"name": "ai-code-reviewers", "version": __version__},
        "run": {
            "id": uuid.uuid4().hex[:12],
            "started_at": started,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "inputs": sorted(["diff", *inputs]),
        },
        "change": {"files": len(files), "paths": [f.path for f in files]},
        "selector": {
            "status": selector["status"],
            "detail": selector["detail"],
            "required": [{"id": k, "reason": v} for k, v in sorted(selector["required"].items())],
        },
        "classifiers": results,
        "labels": flat,
    }
