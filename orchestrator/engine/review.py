"""Review pipeline: diff -> rules + routed model calls -> merged findings -> gate -> result."""

from __future__ import annotations

import datetime as dt
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from orchestrator import __version__, agents
from orchestrator import config as cfg
from orchestrator.contracts import RESULT_SCHEMA, SEVERITIES, AdapterError, Finding, GenerationRequest, ModelAdapter, severity_rank
from orchestrator.engine import artifact, confidence, coverage, gate, instructions, links, parse, prompt
from orchestrator.engine import diff as diffmod
from orchestrator.engine.adapters import load_adapter
from orchestrator.engine.classify import Classification
from orchestrator.engine.rules import run_companions, run_expectations, run_rules
from orchestrator.recovery.audit import Audit
from orchestrator.recovery.cache import CompletionCache, key_for
from orchestrator.recovery.retry import CircuitBreaker, call_with_retry
from orchestrator.routing import router


class ReviewContext:
    def __init__(self, profile: dict, policy: dict, audit: Audit, root: Path):
        self.profile, self.policy, self.audit, self.root = profile, policy, audit, root
        b = profile.get("budget", {})
        self.max_calls = int(b.get("max_model_calls", 8))
        self.deadline = time.monotonic() + float(b.get("review_timeout_s", 600))
        self.calls = {"total": 0, "cached": 0, "failed": 0}
        self.infra_errors: list[str] = []
        self.parse_stats: list[dict] = []
        r = profile.get("retry", {})
        self.retry = dict(
            attempts=int(r.get("attempts", 3)), base_delay_s=float(r.get("base_delay_s", 1)), max_delay_s=float(r.get("max_delay_s", 8))
        )
        c = profile.get("cache", {})
        self.cache = CompletionCache(c.get("dir", ".acr-cache"), audit, enabled=bool(c.get("enabled", True)))
        self.instructions = instructions.Instructions()
        self.classification = Classification()
        self.dropped_pairs = 0


def _breaker(ctx: ReviewContext, adapter: ModelAdapter) -> CircuitBreaker:
    c = ctx.profile.get("circuit", {})
    return CircuitBreaker.for_key(adapter.endpoint, int(c.get("failure_threshold", 3)), float(c.get("cooldown_s", 60)))


def _generate(ctx: ReviewContext, adapter: ModelAdapter, req: GenerationRequest, model_digest: str | None) -> str:
    key = key_for(
        wrapper=adapter.endpoint,
        model=req.model,
        digest=model_digest,
        system=req.system,
        prompt=req.prompt,
        t=req.temperature,
        seed=req.seed,
        n=req.max_tokens,
        ctx=req.num_ctx,
        raw=req.raw,
    )
    cached = ctx.cache.get(key)
    ctx.calls["total"] += 1
    if cached is not None:
        ctx.calls["cached"] += 1
        return cached
    remaining = ctx.deadline - time.monotonic()
    if remaining <= 0:
        ctx.audit.record("review_deadline_exceeded", op="generate", model=req.model)
        raise AdapterError("review deadline exceeded")
    req.timeout_s = min(req.timeout_s, remaining)
    completion = call_with_retry(
        lambda: adapter.generate(req),
        **ctx.retry,
        deadline=ctx.deadline,
        breaker=_breaker(ctx, adapter),
        audit=ctx.audit,
        op=f"generate:{req.model}",
    )
    ctx.cache.put(key, completion.text)
    return completion.text


def _prepare_runtime(ctx: ReviewContext, routes: list[router.Route]) -> tuple[ModelAdapter | None, dict[str, str | None]]:
    """Health-check the runtime, verify model integrity, optionally pull models. Returns adapter + digests."""
    runtime = ctx.profile.get("runtime", {})
    wanted = [r for r in routes if r.model]
    if not wanted:
        return None, {}
    try:
        adapter = load_adapter(runtime.get("wrapper", "ollama"), runtime, ctx.root)
        health = call_with_retry(
            lambda: _health_or_raise(adapter),
            **ctx.retry,
            deadline=ctx.deadline,
            breaker=_breaker(ctx, adapter),
            audit=ctx.audit,
            op="health",
        )
    except (AdapterError, KeyError, ValueError) as e:
        ctx.infra_errors.append(f"model runtime unavailable: {e}")
        ctx.audit.record("fallback_rules_only", reason=str(e))
        for r in wanted:
            r.reason, r.model = f"rules-only: runtime unavailable ({e})", None
        return None, {}
    available = {m.get("name"): m.get("digest") for m in health.models} | {m.get("model"): m.get("digest") for m in health.models}
    digests: dict[str, str | None] = {}
    for r in wanted:
        m = r.model
        if available and m.ref not in available and runtime.get("auto_pull", False) and hasattr(adapter, "pull"):
            try:
                ctx.audit.record("model_pull", model=m.ref)
                call_with_retry(
                    lambda ref=m.ref: adapter.pull(ref),
                    **ctx.retry,
                    deadline=ctx.deadline,
                    breaker=None,
                    audit=ctx.audit,
                    op=f"pull:{m.ref}",
                )
                available = {x.get("name"): x.get("digest") for x in adapter.health().models}
            except AdapterError as e:
                ctx.audit.record("model_pull_failed", model=m.ref, error=str(e))
        digest = available.get(m.ref)
        if m.digest and digest and not digest.startswith(m.digest.removeprefix("sha256:")):
            ctx.audit.record("model_integrity_mismatch", model=m.ref, expected=m.digest, actual=digest)
            ctx.infra_errors.append(f"{m.ref}: digest mismatch")
            r.reason, r.model = "rules-only: model digest mismatch", None
            continue
        digests[m.ref] = digest
    return adapter, digests


def _health_or_raise(adapter: ModelAdapter):
    h = adapter.health()
    if not h.ok:
        raise AdapterError(h.detail, transient=True)
    return h


def _model_findings(
    ctx: ReviewContext, adapter: ModelAdapter, route: router.Route, files: list[diffmod.FileDiff], digest: str | None, skipped: list[str]
) -> list[Finding]:
    gen = ctx.profile.get("generation", {})
    allows = ctx.classification.allows

    def wanted(f: diffmod.FileDiff, s: cfg.Skill) -> bool:
        return f.matches(s.file_globs, s.languages, s.exclude_globs) and allows(f.path, s.category)

    if ctx.classification.active:  # pairs the classifier kept away from the model
        ctx.dropped_pairs += sum(
            1 for f in files for s in route.skills if f.matches(s.file_globs, s.languages, s.exclude_globs) and not wanted(f, s)
        )
    relevant = [f for f in files if any(wanted(f, s) for s in route.skills)]
    max_chars = int(ctx.profile.get("budget", {}).get("max_diff_chars", 24000))
    # Without a classification every file goes to every skill of the route. With one, files are
    # batched only with files that need the same skills, so a request never carries a dropped pair.
    groups: dict[tuple[str, ...], list[diffmod.FileDiff]] = {}
    for f in relevant:
        key = tuple(s.id for s in route.skills if wanted(f, s)) if ctx.classification.active else ()
        groups.setdefault(key, []).append(f)
    chunks: list[list[diffmod.FileDiff]] = []
    chunk_skills: list[list[cfg.Skill]] = []
    for key, group in groups.items():
        cs, too_big = diffmod.chunk(group, max_chars)
        skipped.extend(p for p in too_big if p not in skipped)
        chunks += cs
        chunk_skills += [[s for s in route.skills if s.id in key] if ctx.classification.active else route.skills] * len(cs)
    if len(chunks) > ctx.max_calls - ctx.calls["total"]:
        dropped = chunks[max(0, ctx.max_calls - ctx.calls["total"]) :]
        ctx.audit.record("budget_limited", tier=route.tier, dropped_chunks=len(dropped))
        skipped.extend(f.path for c in dropped for f in c)
        chunks = chunks[: max(0, ctx.max_calls - ctx.calls["total"])]
        chunk_skills = chunk_skills[: len(chunks)]
    m = route.model

    def one(work: tuple[list[diffmod.FileDiff], list[cfg.Skill]]) -> list[Finding]:
        chunk, skills = work
        system, user = prompt.build(skills, diffmod.render(chunk), ctx.instructions.text)
        req = GenerationRequest(
            model=m.ref_for(ctx.profile.get("runtime", {}).get("wrapper", "ollama")),
            prompt=user,
            system=system,
            temperature=gen.get("temperature", 0.0),
            seed=gen.get("seed", 42),
            max_tokens=gen.get("max_tokens", 1024),
            num_ctx=gen.get("num_ctx"),
            timeout_s=float(ctx.profile.get("budget", {}).get("call_timeout_s", 120)),
            json_mode=gen.get("json_mode", True),
        )
        try:
            text = _generate(ctx, adapter, req, digest)
        except AdapterError as e:
            ctx.calls["failed"] += 1
            ctx.infra_errors.append(f"{m.ref}: {e}")
            ctx.audit.record("chunk_skipped_model_failure", model=m.ref, files=[f.path for f in chunk])
            return []
        found, stats = parse.to_findings(text, skills, chunk, m.id)
        ctx.parse_stats.append({"model": m.id, **stats})
        # Visible in CI logs (-v): what the model actually contributed for this chunk.
        ctx.audit.record(
            "model_output",
            model=m.id,
            chars=len(text),
            **{k: v for k, v in stats.items() if k != "parse_error"},
            parse_error=stats.get("parse_error"),
        )
        return found

    workers = max(1, int(ctx.profile.get("budget", {}).get("concurrency", 1)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [f for batch in pool.map(one, zip(chunks, chunk_skills, strict=True)) for f in batch]


NEAR_LINES = 1  # models often cite the line next to the one a rule flagged


def merge(findings: list[Finding]) -> list[Finding]:
    """Deduplicate. A model finding within NEAR_LINES of a rule finding in the same file, and no more
    severe than it, corroborates that rule finding instead of being reported again. A more severe one is
    kept: folding it in would lower what the gate sees."""
    out: list[Finding] = []
    seen: dict[tuple, Finding] = {}
    rule_at: dict[tuple[str, int], Finding] = {}
    for f in sorted(findings, key=lambda x: (x.source != "rule", x.location.path, x.location.start_line, x.rule_id)):
        exact = (f.rule_id, f.location.path, f.location.start_line)
        if exact in seen:
            continue
        if f.source == "model":
            near = [
                rule_at[(f.location.path, n)]
                for n in range(f.location.start_line - NEAR_LINES, f.location.start_line + NEAR_LINES + 1)
                if (f.location.path, n) in rule_at and severity_rank(rule_at[(f.location.path, n)].severity) >= severity_rank(f.severity)
            ]
            if near:
                hit = min(near, key=lambda r: (r.category != f.category, abs(r.location.start_line - f.location.start_line)))
                hit.corroborated_by.append(f"{f.model}:{f.rule_id}")
                continue
        elif f.source == "rule":
            rule_at.setdefault((f.location.path, f.location.start_line), f)
        seen[exact] = f
        out.append(f)
    order = {s: i for i, s in enumerate(reversed(SEVERITIES))}
    return sorted(out, key=lambda x: (order[x.severity], x.location.path, x.location.start_line, x.rule_id))


def run_review(
    diff_text: str,
    profile_name: str = "balanced",
    policy_name: str | None = None,
    revision: str | None = None,
    repository: str | None = None,
    audit: Audit | None = None,
    root: Path | None = None,
    team_instructions: instructions.Instructions | None = None,
    min_confidence: str | None = None,
    classification: Classification | None = None,
    agent: agents.Agent | None = None,
) -> dict[str, Any]:
    root = root or cfg.home()
    audit = audit or Audit()
    started = dt.datetime.now(dt.UTC)
    t0 = time.monotonic()
    profile = cfg.env_overrides(cfg.load_profile(profile_name, root))
    policy = cfg.load_policy(policy_name or profile.get("policy", "default"), root)
    ctx = ReviewContext(profile, policy, audit, root)
    if team_instructions is None:
        team_instructions = instructions.load(agent=agent.guidance() if agent else None)
    ctx.instructions = team_instructions
    if classification is not None:
        ctx.classification = classification
    all_skills = cfg.load_skills(root)
    skills = cfg.select_skills(profile.get("skills", ["*"]), all_skills) if agent is None else agents.select_skills(agent, all_skills)
    models = cfg.load_models(root)
    files = diffmod.parse(diff_text)
    max_files = int(profile.get("budget", {}).get("max_files", 200))
    skipped = [f.path for f in files[max_files:]]
    files = files[:max_files]

    min_conf, min_conf_source = confidence.resolve(policy, min_confidence)
    hidden: list[Finding] = []
    legacy_raw = None
    findings: list[Finding] = []
    routes: list[router.Route] = []
    model_backed: set[str] = set()
    cov = None
    if profile.get("mode") == "legacy":
        legacy_raw = _legacy(ctx, skills, diff_text, models)
    else:
        if profile.get("rules", {}).get("enabled", True):
            for s in skills:
                findings += run_rules(s, files) + run_companions(s, files) + run_expectations(s, files)
        routes = router.plan(skills, profile, models, policy)
        if files and profile.get("routing", {}).get("tiers"):
            for r in routes:
                if r.model is None:  # a model was intended but could not be used: degraded, never silent
                    ctx.infra_errors.append(f"{r.tier} tier: {r.reason}")
        if files:
            adapter, digests = _prepare_runtime(ctx, routes)
            for r in routes:
                if adapter and r.model:
                    errors_before = len(ctx.infra_errors)
                    findings += _model_findings(ctx, adapter, r, files, digests.get(r.model.ref), skipped)
                    if len(ctx.infra_errors) == errors_before:  # a failed tier does not count as coverage
                        model_backed.update(s.id for s in r.skills)
        findings = merge(findings)
        findings, hidden = confidence.split(findings, min_conf)
        by_path = {f.path: f for f in files}
        for f in findings:  # place findings inside lifecycle artifacts by section
            if artifact.is_artifact(f.location.path) and f.location.path in by_path:
                f.location.anchor = artifact.anchor(by_path[f.location.path].added, f.location.start_line)
    cov = coverage.compute(skills, files, model_backed, ctx.classification.allows)
    baseline_file = policy.get("baseline", {}).get("file")
    gate.apply_baseline(findings, gate.load_baseline(root / baseline_file if baseline_file else None), audit)
    g = gate.evaluate(findings, policy, ctx.infra_errors, cov["uncovered"] if cov else None)
    if legacy_raw is not None:
        g = _legacy_gate(ctx, legacy_raw)

    used = {r.model.id: r.model for r in routes if r.model}
    fdicts = [f.to_dict() for f in findings]
    for d in fdicts:  # traceability: exact lines at the reviewed revision + the rule's documentation
        loc = d["location"]
        d["links"] = {
            "location": artifact.web_url(repository, loc["path"])
            if artifact.is_artifact(loc["path"])
            else links.location_url(repository, revision, loc["path"], loc["start_line"], loc["end_line"]),
            "rule": links.rule_url(d["rule_id"], d["skill"], __version__),
        }
    return {
        "schema": RESULT_SCHEMA,
        "tool": {"name": "ai-code-reviewers", "version": __version__},
        "run": {
            "id": str(uuid.uuid4()),
            "started_at": started.isoformat(timespec="seconds"),
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "profile": profile.get("id", profile_name),
            "agent": {"id": agent.id, "version": agent.version} if agent else None,
            "policy": {"id": policy.get("id", "default"), "version": policy.get("version", "0")},
            "revision": revision,
            "repository": repository,
            "source": {
                "files_reviewed": len(files),
                "files_skipped": sorted(set(skipped)),
                "added_lines": sum(len(f.added) for f in files),
            },
            "skills": [{"id": s.id, "version": s.version} for s in skills],
            "models": [
                {"id": m.id, "ref": m.ref, "tier": m.tier, "status": m.status, "license": m.license, "digest": m.digest or None}
                for m in used.values()
            ],
            "routing": [r.to_dict() for r in routes],
            "calls": ctx.calls,
            "parse": ctx.parse_stats,
            "degraded": bool(ctx.infra_errors),
            "infrastructure_errors": ctx.infra_errors,
            "instructions": ctx.instructions.sources,
            "coverage": cov,
            "classification": ctx.classification.summary(ctx.dropped_pairs) if classification is not None else None,
            "confidence": confidence.record(min_conf, min_conf_source, [f.severity for f in hidden]),
            "recovery_events": audit.events,
            "links": {
                "commit": links.commit_url(repository, revision),
                "ci_run": links.ci_run_url(),
                "rules": f"{links.docs_base(__version__)}/rules.md",
            },
            "legacy_raw_output": legacy_raw,
        },
        "findings": fdicts,
        "summary": {
            "total": len(fdicts),
            "by_severity": {s: sum(1 for f in fdicts if f["severity"] == s) for s in reversed(SEVERITIES)},
            "by_source": {s: sum(1 for f in fdicts if f["source"] == s) for s in ("rule", "model")},
            "verified": sum(1 for f in fdicts if f["kind"] == "verified"),
        },
        "gate": g,
    }


# --- legacy mode: behaviour-compatible with Firefly's ReviewGate.java -------------------


def _legacy(ctx: ReviewContext, skills: list[cfg.Skill], diff_text: str, models) -> str | None:
    skill = next((s for s in skills if s.output == "legacy-severity"), None)
    model_ref = ctx.profile.get("routing", {}).get("small_model", "")
    if skill is None or not model_ref.strip():
        ctx.infra_errors.append("No model: set LLM_MODEL or pass --model <model-id>")
        return None
    if not diff_text.strip():
        return "SEVERITY: NONE\nSUMMARY: empty diff, nothing to review"
    runtime = ctx.profile.get("runtime", {})
    try:
        adapter = load_adapter(runtime.get("wrapper", "ollama"), runtime, ctx.root)
        req = GenerationRequest(
            model=model_ref,
            prompt=prompt.build_legacy(skill, diff_text),
            raw=True,
            timeout_s=float(ctx.profile.get("budget", {}).get("call_timeout_s", 120)),
        )
        return _generate(ctx, adapter, req, None)
    except AdapterError as e:
        ctx.infra_errors.append(f"Could not reach the model runtime: {e}")
        return None


def _legacy_gate(ctx: ReviewContext, raw: str | None) -> dict:
    if raw is None:
        return {
            "status": "error",
            "exit_code": 2,
            "legacy_severity": "NONE",
            "reasons": ctx.infra_errors,
            "blocking_findings": 0,
            "suppressed_findings": 0,
        }
    sev = parse.legacy_severity(raw)
    status = {"BLOCK": "block", "MINOR": "warn"}.get(sev, "pass")
    return {
        "status": status,
        "exit_code": 1 if sev == "BLOCK" else 0,
        "legacy_severity": sev,
        "reasons": [],
        "blocking_findings": int(sev == "BLOCK"),
        "suppressed_findings": 0,
    }
