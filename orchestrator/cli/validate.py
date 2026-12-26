"""`acr validate`: structural, schema, rule-example and permission checks for the repository."""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import re
from pathlib import Path

from orchestrator import agents, schema
from orchestrator import config as cfg
from orchestrator.engine import analyzers

REQUIRED_FILES = [
    "README.md",
    "AGENTS.md",
    "LICENSE",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "infrastructure/tasks.py",
    ".env.example",
    "compose.yaml",
    "pyproject.toml",
]
NETWORK_MODULES = {"socket", "urllib", "urllib.request", "http.client", "requests", "httpx", "aiohttp", "orchestrator.engine.http"}
SUBPROCESS_MODULES = {"subprocess", "pty", "multiprocessing"}
SUBPROCESS_CALLS = {"system", "popen", "execv", "execve", "execvp", "spawnv", "spawnl", "startfile"}


class Report:
    def __init__(self):
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.checked = 0

    def err(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def check_structure(root: Path, r: Report) -> None:
    for f in REQUIRED_FILES:
        r.checked += 1
        if not (root / f).exists():
            r.err(f"missing required file: {f}")


def check_skills(root: Path, r: Report) -> None:
    seen_ids, seen_rules = {}, {}
    for mf in cfg.skill_manifests(root):
        rel = mf.relative_to(root) if mf.is_relative_to(root) else mf
        d = cfg.load_toml(mf)
        r.checked += 1
        for e in schema.validate(d, schema.load("skill")):
            r.err(f"{rel}: {e}")
        sid = d.get("id")
        if sid in seen_ids:
            r.err(f"{rel}: duplicate skill id {sid} (also {seen_ids[sid]})")
        seen_ids[sid] = rel
        p = d.get("prompt")
        if p and not (mf.parent / p.get("file", "")).exists():
            r.err(f"{rel}: prompt file {p.get('file')} not found")
        if d.get("tier", "none") != "none" and not p:
            r.err(f"{rel}: tier {d['tier']} requires a [prompt]")
        if not p and not d.get("rules") and not d.get("companions") and not d.get("expects"):
            r.err(f"{rel}: skill has neither rules, companions, expectations nor a prompt")
        for rule in d.get("rules", []):
            rid = rule.get("id")
            if rid in seen_rules:
                r.err(f"{rel}: duplicate rule id {rid} (also {seen_rules[rid]})")
            seen_rules[rid] = rel
            try:
                rx = re.compile(rule["pattern"])
                neg = re.compile(rule["unless"]) if rule.get("unless") else None
            except (re.error, KeyError) as e:
                r.err(f"{rel}: rule {rid}: invalid regex: {e}")
                continue
            if rule.get("analyzer") and rule["analyzer"] not in analyzers.REGISTRY:
                r.err(f"{rel}: rule {rid}: unknown analyzer {rule['analyzer']!r}")
                continue
            ex = rule.get("examples", {})
            for s in ex.get("match", []):
                r.checked += 1
                if not _rule_fires(rule, rx, neg, s):
                    r.err(f"{rel}: rule {rid} should match example {s!r}")
            for s in ex.get("no_match", []):
                r.checked += 1
                if _rule_fires(rule, rx, neg, s):
                    r.err(f"{rel}: rule {rid} should NOT match example {s!r}")
        for c in d.get("companions", []):
            cid = c.get("id")
            if cid in seen_rules:
                r.err(f"{rel}: duplicate rule id {cid} (also {seen_rules[cid]})")
            seen_rules[cid] = rel
            check_companion(rel, d, c, r)
        for e in d.get("expects", []):
            eid = e.get("id")
            if eid in seen_rules:
                r.err(f"{rel}: duplicate rule id {eid} (also {seen_rules[eid]})")
            seen_rules[eid] = rel
            check_expectation(rel, e, r)


def check_agents(root: Path, r: Report) -> None:
    skills = cfg.load_skills(root)
    seen: dict[str, Path] = {}
    for mf in agents.manifests(root):
        rel = mf.relative_to(root) if mf.is_relative_to(root) else mf
        d = cfg.load_toml(mf)
        r.checked += 1
        errs = schema.validate(d, schema.load("agent"))
        for e in errs:
            r.err(f"{rel}: {e}")
        if errs:
            continue
        if d["id"] in seen:
            r.err(f"{rel}: duplicate agent id {d['id']} (also {seen[d['id']]})")
        seen[d["id"]] = rel
        if d.get("prompt") and not (mf.parent / d["prompt"]).is_file():
            r.err(f"{rel}: prompt file {d['prompt']} not found")
        for pattern in d["skills"]:
            if not cfg.select_skills([pattern], skills):
                r.err(f"{rel}: {pattern!r} matches no skill")


def _rule_fires(rule: dict, rx: re.Pattern, neg: re.Pattern | None, example: str) -> bool:
    """Regex (+ unless) on the example, as the engine applies it; analyzer rules must also be confirmed.

    Multi-line examples of line-scoped rules are checked line by line (``unless`` sees only the
    candidate line, like the engine); block-scoped and single-line examples as a whole.
    """
    lines = example.split("\n")
    if rule.get("scope") == "block" or len(lines) == 1:
        if not rx.search(example) or (neg and neg.search(example)):
            return False
        idx = next((i for i, line in enumerate(lines) if rx.search(line)), 0)
    else:
        hits = [i for i, line in enumerate(lines) if rx.search(line) and not (neg and neg.search(line))]
        if not hits:
            return False
        idx = hits[0]
    if not rule.get("analyzer"):
        return True
    verdict = analyzers.get(rule["analyzer"])(lines, idx)
    return bool(verdict) or (verdict is None and rule.get("analyzer_fallback", "keep") == "keep")


def _simulated_diff(example: dict) -> list:
    from orchestrator.engine import diff as diffmod

    line = example.get("line", "x")
    return diffmod.parse("".join(f"--- a/{p}\n+++ b/{p}\n@@ -0,0 +1 @@\n+{line}\n" for p in example.get("files", [])))


def check_companion(rel: Path, manifest: dict, c: dict, r: Report) -> None:
    """A companion's examples are simulated diffs: each `flag` must fire it, each `pass` must not."""
    from orchestrator.engine.rules import run_companions

    cid = c.get("id")
    if not c.get("when") or not c.get("requires"):
        r.err(f"{rel}: companion {cid}: `when` and `requires` must be non-empty")
        return
    try:
        re.compile(c.get("pattern", ""))
    except re.error as e:
        r.err(f"{rel}: companion {cid}: invalid regex: {e}")
        return
    skill = cfg.Skill(
        id=manifest.get("id", "?"),
        version=manifest.get("version", "0.0.0"),
        category=manifest.get("category", "maintainability"),
        description="",
        path=Path(),
        languages=manifest.get("languages", ["*"]),
        file_globs=manifest.get("file_globs", ["*"]),
        exclude_globs=manifest.get("exclude_globs", []),
        tier="none",
        prompt=None,
        output="findings-json",
        rules=[],
        companions=[c],
    )
    ex = c.get("examples", {})
    for want, cases in ((True, ex.get("flag", [])), (False, ex.get("pass", []))):
        for case in cases:
            r.checked += 1
            if bool(run_companions(skill, _simulated_diff(case))) != want:
                verb = "fire" if want else "NOT fire"
                r.err(f"{rel}: companion {cid} should {verb} for example {case}")


def check_expectation(rel: Path, e: dict, r: Report) -> None:
    """An expectation's examples are whole documents: each `flag` must fire it, each `pass` must not."""
    from orchestrator.engine.rules import expectation_fires

    eid = e.get("id")
    if not e.get("pattern"):
        r.err(f"{rel}: expectation {eid}: `pattern` must be non-empty")
        return
    try:
        for key in ("pattern", "when", "unless"):
            if e.get(key):
                re.compile(e[key])
    except re.error as err:
        r.err(f"{rel}: expectation {eid}: invalid regex: {err}")
        return
    ex = e.get("examples", {})
    for want, docs in ((True, ex.get("flag", [])), (False, ex.get("pass", []))):
        for doc in docs:
            r.checked += 1
            if expectation_fires(e, doc) != want:
                verb = "fire" if want else "NOT fire"
                r.err(f"{rel}: expectation {eid} should {verb} for example {doc!r}")


def check_classifiers(root: Path, r: Report) -> None:
    from orchestrator.engine import classifiers as clf

    seen_ids: dict[str, Path] = {}
    seen_rules: dict[str, Path] = {}
    # A drop-in replaces a built-in with the same id: rule ids need only be unique among the manifests in effect.
    loaded = [(mf, cfg.load_toml(mf)) for mf in clf.manifests(root)]
    effective = {d.get("id"): mf for mf, d in loaded}
    for mf, d in loaded:
        rel = mf.relative_to(root) if mf.is_relative_to(root) else mf
        r.checked += 1
        errs = schema.validate(d, schema.load("classifier"))
        for e in errs:
            r.err(f"{rel}: {e}")
        if errs:
            continue
        cid = d["id"]
        if cid in seen_ids and seen_ids[cid].parent.parent == mf.parent.parent:
            r.err(f"{rel}: duplicate classifier id {cid} (also {seen_ids[cid]})")
        seen_ids[cid] = rel
        if d.get("engine") == "selector" and cid != clf.SELECTOR:
            r.err(f"{rel}: only the `{clf.SELECTOR}` classifier may use the selector engine")
        if d.get("engine") and d["decided_by"] == "rules" and d["engine"] != "selector":
            r.err(f'{rel}: engine {d["engine"]} needs decided_by = "rules+engine"')
        labels = d.get("labels", {})
        for name, spec in labels.items():
            kind = spec["type"]
            if kind == "level" and not spec.get("levels"):
                r.err(f"{rel}: label {name}: a level label needs `levels`")
            for key in ("default", "on_failure"):
                if kind in ("bool", "level") and key not in spec:
                    r.err(f"{rel}: label {name}: missing {key}")
                    continue
                v = spec.get(key)
                ok = (
                    v is None
                    or (kind == "bool" and (isinstance(v, bool) or (key == "on_failure" and v == "unknown")))
                    or (kind == "level" and v in spec.get("levels", []))
                    or (kind == "number" and isinstance(v, (int, float)) and not isinstance(v, bool))
                )
                if not ok:
                    r.err(f"{rel}: label {name}: {key} {v!r} is not a valid {kind}")
        for rule in d.get("rules", []):
            rid = rule["id"]
            r.checked += 1
            if rid in seen_rules and effective.get(cid) == mf:
                r.err(f"{rel}: duplicate rule id {rid} (also {seen_rules[rid]})")
            if effective.get(cid) == mf:
                seen_rules[rid] = rel
            spec = labels.get(rule["label"])
            if spec is None:
                r.err(f"{rel}: {rid}: label {rule['label']} is not declared")
                continue
            value = rule.get("value", True)
            if (
                (spec["type"] == "bool" and value is not True and value is not False)
                or (spec["type"] == "level" and value not in spec.get("levels", []))
                or spec["type"] == "number"
            ):
                r.err(f"{rel}: {rid}: value {value!r} does not fit {spec['type']} label {rule['label']}")
            try:
                for key in ("added", "removed", "lines", "unless"):
                    if rule.get(key):
                        re.compile(rule[key])
            except re.error as e:
                r.err(f"{rel}: {rid}: bad regex: {e}")
                continue
            ex = rule.get("examples", {})
            line_rule = clf._has_line_pattern(rule)
            if line_rule and not ex.get("match"):
                r.err(f"{rel}: {rid}: needs examples.match")
            if not line_rule and not ex.get("paths"):
                r.err(f"{rel}: {rid}: needs examples.paths")
            probe = {**rule, "paths": ["*"], "exclude": [], "status": None}
            for text in ex.get("match", []):
                if not clf.line_hits(probe, clf.ChangedFile("x", added=[(1, text)], removed=[(1, text)])):
                    r.err(f"{rel}: {rid}: example should match: {text!r}")
            for text in ex.get("no_match", []):
                if clf.line_hits(probe, clf.ChangedFile("x", added=[(1, text)], removed=[(1, text)])):
                    r.err(f"{rel}: {rid}: example should not match: {text!r}")
            path_probe = {**rule, "status": None}
            for p in ex.get("paths", []):
                if not clf._file_qualifies(path_probe, clf.ChangedFile(p)):
                    r.err(f"{rel}: {rid}: path example should qualify: {p!r}")
            for p in ex.get("not_paths", []):
                if clf._file_qualifies(path_probe, clf.ChangedFile(p)):
                    r.err(f"{rel}: {rid}: path example should not qualify: {p!r}")
        if d.get("engine") == "coverage-delta":
            for k in ("source_globs", "test_globs"):
                if not d.get("params", {}).get(k):
                    r.err(f"{rel}: coverage-delta needs params.{k}")
    if clf.SELECTOR not in seen_ids:
        r.err(f"classifiers: no `{clf.SELECTOR}` classifier")


def check_models(root: Path, r: Report) -> None:
    for mf in sorted((root / "models" / "registry").glob("*.toml")):
        rel = mf.relative_to(root)
        d = cfg.load_toml(mf)
        r.checked += 1
        for e in schema.validate(d, schema.load("model")):
            r.err(f"{rel}: {e}")
        if d.get("id") != mf.stem:
            r.err(f"{rel}: id {d.get('id')!r} must equal the file name")
        if d.get("status") == "approved" and not d.get("integrity", {}).get("digest"):
            r.err(f"{rel}: approved models must have a pinned digest")
        if not d.get("integrity", {}).get("digest"):
            r.warn(f"{rel}: digest not pinned (status {d.get('status')})")


def _imports(tree: ast.AST) -> set[str]:
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
            mods |= {f"{node.module}.{a.name}" for a in node.names}
    return mods


def check_wrapper_permissions(manifest: dict, source: str) -> list[str]:
    """Static least-privilege check: code may only use capabilities its manifest declares."""
    perms = manifest.get("permissions", {})
    tree = ast.parse(source)
    mods = _imports(tree)
    problems = []
    if not perms.get("subprocess"):
        bad = {m for m in mods if m.split(".")[0] in SUBPROCESS_MODULES}
        calls = {
            n.attr
            for n in ast.walk(tree)
            if isinstance(n, ast.Attribute) and n.attr in SUBPROCESS_CALLS and isinstance(n.value, ast.Name) and n.value.id == "os"
        }
        if bad or calls:
            problems.append(f"uses process execution ({', '.join(sorted(bad | calls))}) but permissions.subprocess = false")
    if perms.get("network") == "none":
        bad = {m for m in mods if m in NETWORK_MODULES or m.split(".")[0] in {"socket", "requests", "httpx", "aiohttp"}}
        if bad:
            problems.append(f"uses network modules ({', '.join(sorted(bad))}) but permissions.network = none")
    elif perms.get("network") == "allowlist":
        raw = {
            m
            for m in mods
            if m.split(".")[0] in {"socket", "requests", "httpx", "aiohttp"} or m.startswith("urllib") or m.startswith("http.client")
        }
        if raw:
            problems.append(f"bypasses the egress allowlist ({', '.join(sorted(raw))}); use orchestrator.engine.http")
    if perms.get("filesystem") == "none":
        opens = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "open"]
        if opens:
            problems.append("calls open() but permissions.filesystem = none")
    return problems


def check_wrappers(root: Path, r: Report) -> None:
    for mf in sorted((root / "wrappers").rglob("wrapper.toml")):
        rel = mf.relative_to(root)
        d = cfg.load_toml(mf)
        r.checked += 1
        for e in schema.validate(d, schema.load("wrapper")):
            r.err(f"{rel}: {e}")
        file = d.get("entrypoint", ":").split(":")[0]
        src = mf.parent / file
        if not src.exists():
            r.err(f"{rel}: entrypoint file {file} not found")
            continue
        for p in check_wrapper_permissions(d, src.read_text(encoding="utf-8")):
            r.err(f"{rel}: permission violation: {p}")


def check_profiles(root: Path, r: Report) -> None:
    skills = cfg.load_skills(root)
    models = cfg.load_models(root)
    wrappers = {cfg.load_toml(m)["id"] for m in (root / "wrappers").rglob("wrapper.toml")}
    for mf in sorted((root / "profiles").glob("*/profile.toml")):
        rel = mf.relative_to(root)
        r.checked += 1
        p = cfg.load_profile(mf.parent.name, root)
        for e in schema.validate(p, schema.load("profile")):
            r.err(f"{rel}: {e}")
        if not cfg.select_skills(p.get("skills", []), skills):
            r.err(f"{rel}: skill selection matches no skills")
        if p.get("runtime", {}).get("wrapper") not in wrappers:
            r.err(f"{rel}: unknown wrapper {p.get('runtime', {}).get('wrapper')}")
        if not (root / "policies" / "review" / f"{p.get('policy')}.toml").exists():
            r.err(f"{rel}: unknown policy {p.get('policy')}")
        for tier in p.get("routing", {}).get("tiers", []):
            name = p["routing"].get(f"{tier}_model", "")
            if name and name not in models:
                r.warn(f"{rel}: {tier}_model {name!r} is not in the model registry")


def check_policies(root: Path, r: Report) -> None:
    for mf in sorted((root / "policies" / "review").glob("*.toml")):
        r.checked += 1
        d = cfg.load_toml(mf)
        for key in ("id", "version", "gate"):
            if key not in d:
                r.err(f"{mf.relative_to(root)}: missing '{key}'")
        g = d.get("gate", {})
        for key in ("min_confidence", "model_min_confidence_to_block"):
            if key in g and g[key] not in ("low", "medium", "high"):
                r.err(f"{mf.relative_to(root)}: gate.{key} must be low, medium or high, not {g[key]!r}")
    bl = root / "policies" / "security" / "baseline.json"
    if bl.exists():
        data = json.loads(bl.read_text())
        for i, e in enumerate(data.get("exceptions", [])):
            r.checked += 1
            missing = [k for k in ("fingerprint", "reason", "expires", "owner") if not e.get(k)]
            if missing:
                r.err(f"baseline exception #{i}: missing {missing}")
            elif dt.date.fromisoformat(e["expires"]) < dt.date.today():
                r.warn(f"baseline exception {e['fingerprint']} expired on {e['expires']}")


def fixture_manifest(root: Path) -> str:
    fx = root / "benchmarks" / "fixtures"
    lines = []
    for f in sorted(p for p in fx.rglob("*") if p.is_file() and p.name != "MANIFEST.sha256"):
        lines.append(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(fx).as_posix()}")
    return "\n".join(lines) + "\n"


def check_fixtures(root: Path, r: Report) -> None:
    mf = root / "benchmarks" / "fixtures" / "MANIFEST.sha256"
    r.checked += 1
    if not mf.exists():
        r.err("benchmarks/fixtures/MANIFEST.sha256 missing (run: acr bench --update-manifest)")
    elif mf.read_text() != fixture_manifest(root):
        r.err("protected benchmark fixtures changed without updating MANIFEST.sha256 (acr bench --update-manifest)")


def run(root: Path | None = None, skip: set[str] | None = None) -> Report:
    root = root or cfg.home()
    r = Report()
    for check in (
        check_structure,
        check_skills,
        check_agents,
        check_classifiers,
        check_models,
        check_wrappers,
        check_profiles,
        check_policies,
        check_fixtures,
    ):
        if check.__name__.removeprefix("check_") in (skip or set()):
            continue
        try:
            check(root, r)
        except Exception as e:  # noqa: BLE001 - a crashing check is itself a validation failure
            r.err(f"{check.__name__} crashed: {type(e).__name__}: {e}")
    return r
