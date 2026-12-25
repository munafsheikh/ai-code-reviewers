#!/usr/bin/env python3
"""Check the README's behaviour claims against a real reviewer image, the way a user would run it.

    verify_claims.py [REVIEWER_IMAGE] [RUNTIME_IMAGE]

Each claim is run in a hardened container (read-only, no capabilities) and printed PASS or FAIL.
The runtime image is optional; without it the claims that need a model are reported SKIP.
Exit 0 only when no claim fails.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "benchmarks" / "fixtures"
HARD = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--tmpfs", "/tmp"]  # noqa: S108 - tmpfs mount inside the container, not a host path
results: list[tuple[str, str, str]] = []


def docker(*args: str, stdin: bytes | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], input=stdin, capture_output=True, timeout=timeout)


def review(image: str, fixture: str | None, *args: str, network: str = "none", env: dict | None = None, stdin: bytes | None = None):
    envs = [x for k, v in (env or {}).items() for x in ("-e", f"{k}={v}")]
    data = stdin if stdin is not None else (FIX / fixture / "diff.patch").read_bytes()
    return docker("run", "--rm", "-i", *HARD, "--network", network, *envs, image, "review", *args, stdin=data)


def claim(name: str, ok: bool | None, detail: str = "") -> None:
    status = "SKIP" if ok is None else "PASS" if ok else "FAIL"
    results.append((status, name, detail))
    print(f"  {status}  {name}" + (f" — {detail}" if detail and status != "PASS" else ""), flush=True)


def as_json(p: subprocess.CompletedProcess) -> dict:
    return json.loads(p.stdout)


def main(reviewer: str, runtime: str | None) -> int:
    print(f"Reviewer: {reviewer}\nRuntime:  {runtime or '(none: model claims skipped)'}\n")

    # Exit codes: 0 pass/warn, 1 blocked, 2 could not review.
    clean = review(reviewer, "python-clean", "--profile", "offline", "--format", "json")
    claim("exit 0 on a clean change", clean.returncode == 0, f"rc={clean.returncode}")
    bad = review(reviewer, "java-leak-injection", "--profile", "offline", "--format", "json")
    claim("exit 1 when blocked", bad.returncode == 1, f"rc={bad.returncode}")
    junk = docker("run", "--rm", *HARD, "--network", "none", reviewer, "review", "--diff", "/nonexistent")
    claim("exit 2 on bad input", junk.returncode == 2, f"rc={junk.returncode}")
    claim("rules-only review runs with no network interface", bad.returncode == 1 and bool(bad.stdout))

    # Honest output: every finding carries the documented fields.
    r = as_json(bad)
    need = {"location", "severity", "explanation", "evidence", "remediation", "confidence", "kind"}
    missing = [f.get("rule_id") for f in r["findings"] if not need <= set(f) or f["kind"] not in ("verified", "hypothesis")]
    claim(
        "findings have location, severity, explanation, evidence, remediation, confidence, verified/hypothesis",
        bool(r["findings"]) and not missing,
        f"incomplete: {missing}",
    )
    claim("confidence is low/medium/high", all(f["confidence"] in ("low", "medium", "high") for f in r["findings"]))

    # Secrets redacted in evidence.
    patch = (FIX / "secrets-config" / "diff.patch").read_text()
    secrets = [m for m in re.findall(r"""['"=:]\s*['"]?([A-Za-z0-9/+_\-]{16,})""", patch) if not m.isalpha()]
    sec = as_json(review(reviewer, "secrets-config", "--profile", "offline", "--format", "json"))
    leaked = [s for s in secrets for f in sec["findings"] if s in json.dumps(f)]
    claim("secrets are redacted in evidence", bool(sec["findings"]) and not leaked, f"leaked {len(leaked)}")

    # Output formats.
    sarif = review(reviewer, "java-leak-injection", "--profile", "offline", "--format", "sarif")
    claim("SARIF 2.1.0", sarif.returncode == 1 and json.loads(sarif.stdout).get("version") == "2.1.0")
    md = review(reviewer, "java-leak-injection", "--profile", "offline", "--format", "markdown")
    claim("Markdown report", md.returncode == 1 and md.stdout.lstrip().startswith(b"#"))
    legacy = review(reviewer, "java-leak-injection", "--profile", "offline", "--format", "legacy")
    claim("legacy text protocol", legacy.returncode == 1 and b"ISSUES:" in legacy.stdout, f"rc={legacy.returncode}")
    nomodel = review(reviewer, "java-leak-injection", "--profile", "legacy", "--format", "legacy")
    claim("legacy profile without LLM_MODEL refuses (exit 2), as documented", nomodel.returncode == 2 and b"LLM_MODEL" in nomodel.stderr)

    # Minimum confidence filters and says what it hid.
    hi = as_json(review(reviewer, "java-leak-injection", "--profile", "offline", "--format", "json", "--min-confidence", "high"))
    hid = hi["run"]["confidence"]
    claim(
        "--min-confidence filters findings and reports what it hid",
        all(f["confidence"] == "high" for f in hi["findings"])
        and len(hi["findings"]) <= len(r["findings"])
        and json.dumps(hid).count("hidden") + json.dumps(hid).count("filtered") > 0,
        json.dumps(hid)[:160],
    )

    # Degrades, never lies: runtime unreachable -> rules still run, `degraded` says so; strict fails.
    down = {"ACR_MODEL_HOST": "http://127.0.0.1:9"}
    deg = review(reviewer, "java-leak-injection", "--profile", "balanced", "--format", "json", env=down)
    d = as_json(deg) if deg.stdout else {}
    claim(
        "runtime down: review degrades to rules and says degraded",
        bool(d) and d["run"]["degraded"] is True and any(f["kind"] == "verified" for f in d["findings"]),
        f"rc={deg.returncode}",
    )
    strict = review(reviewer, "python-clean", "--profile", "balanced", "--policy", "strict", "--format", "json", env=down)
    claim("runtime down: strict policy fails (exit 2)", strict.returncode == 2, f"rc={strict.returncode}")

    # Traceable.
    run = r["run"]
    trace = all(k in run for k in ("profile", "policy", "skills", "models", "routing", "revision", "recovery_events"))
    claim("results record profile, policy, skills, models, routing, revision, recovery events", trace)

    # Issue review (refinement stage).
    issue = json.dumps({"number": 42, "title": "Login broken", "body": "see screenshot", "labels": [{"name": "bug"}], "url": "u"}).encode()
    iss = docker(
        "run",
        "--rm",
        "-i",
        *HARD,
        "--network",
        "none",
        reviewer,
        "review",
        "--issue",
        "-",
        "--profile",
        "offline",
        "--format",
        "json",
        stdin=issue,
    )
    claim(
        "GitHub issue reviewed against a Definition of Ready",
        iss.returncode == 1 and bool(as_json(iss)["findings"]),
        f"rc={iss.returncode}",
    )

    # With the model, on an internal network with no route out.
    if not runtime:
        claim("model review on an internal network", None)
    else:
        net, name = f"acr-claims-{uuid.uuid4().hex[:6]}", f"acr-claims-rt-{uuid.uuid4().hex[:6]}"
        try:
            docker("network", "create", "--internal", net)
            docker("run", "-d", "--name", name, "--network", net, "--network-alias", "llm-runtime", *HARD, runtime)
            m = review(
                reviewer,
                "java-leak-injection",
                "--profile",
                "balanced",
                "--format",
                "json",
                network=net,
                env={"ACR_MODEL_HOST": "http://llm-runtime:11434"},
            )
            mr = as_json(m) if m.stdout else {}
            claim(
                "model review on an internal network",
                bool(mr) and not mr["run"]["degraded"] and mr["run"]["models"],
                f"rc={m.returncode} degraded={mr.get('run', {}).get('degraded')}",
            )
        finally:
            docker("rm", "-f", name)
            docker("network", "rm", net)

    failed = [n for s, n, _ in results if s == "FAIL"]
    print(
        f"\nRESULT: {'PASS' if not failed else 'FAIL'} — {sum(s == 'PASS' for s, _, _ in results)} passed, "
        f"{len(failed)} failed, {sum(s == 'SKIP' for s, _, _ in results)} skipped"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "acr-reviewer:local", sys.argv[2] if len(sys.argv) > 2 else None))
