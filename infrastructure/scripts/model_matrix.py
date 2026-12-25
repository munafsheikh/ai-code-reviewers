"""Plan and report the model-matrix evaluation (stdlib only; runs in the toolbox: docker compose run --rm dev py ...).

model_matrix.py plan  --select <all|small|changed|ids...> [--max-disk-mb N] [--changed-files FILE]
    prints a JSON list of {id, ref, disk_mb, min_ram_mb} for the GitHub Actions matrix
model_matrix.py report <results-dir>
    prints a Markdown comparison of bench results + pull/digest evidence
model_matrix.py pin <results-dir> [registry-dir]
    writes each pulled model's full runtime digest into its unpinned manifest
"""

from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def manifests() -> dict[str, dict]:
    out = {}
    for f in sorted((ROOT / "models/registry").glob("*.toml")):
        d = tomllib.loads(f.read_text())
        out[d["id"]] = d
    return out


def plan(args: list[str]) -> int:
    select, max_disk, changed_file = "small", 6000, None
    ids: list[str] = []
    it = iter(args)
    for a in it:
        if a == "--select":
            select = next(it)
        elif a == "--max-disk-mb":
            max_disk = int(next(it))
        elif a == "--changed-files":
            changed_file = next(it)
        else:
            ids.append(a)
    ms = manifests()
    if select == "all":
        chosen = list(ms)
    elif select == "small":
        chosen = [i for i, d in ms.items() if d["tier"] == "small"]
    elif select == "changed":
        # The caller supplies changed paths (e.g. `git diff --name-only`), so this script needs no git.
        changed = Path(changed_file).read_text().split() if changed_file else []
        chosen = [Path(p).stem for p in changed if p.startswith("models/registry/") and Path(p).stem in ms]
    else:
        chosen = [i for i in select.split() + ids if i in ms]
    rows, skipped = [], []
    for i in chosen:
        d = ms[i]
        (rows if d["resources"]["disk_mb"] <= max_disk else skipped).append(
            {"id": i, "ref": d["source"]["ref"], "disk_mb": d["resources"]["disk_mb"], "min_ram_mb": d["resources"]["min_ram_mb"]}
        )
    for s in skipped:
        print(f"skipped {s['id']}: {s['disk_mb']} MB exceeds runner budget {max_disk} MB (use a larger runner)", file=sys.stderr)
    print(json.dumps(rows))
    return 0


def report(results_dir: str) -> int:
    ms = manifests()
    rows, failed = [], []
    for d in sorted(Path(results_dir).glob("*/result.json")):
        r = json.loads(d.read_text())
        rows.append(r)
    print("### Model matrix\n")
    print("| Model | Ref | Pulled | Digest | Precision | Recall | Gate acc. | Degraded runs | p50 ms | License class |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        b = r.get("bench") or {}
        m = b.get("metrics", {})
        degraded = sum(1 for c in b.get("cases", []) if c.get("degraded"))
        if b.get("cases") and degraded == len(b["cases"]):
            # Every case fell back to rules only: the metrics would be the rules' and look perfect.
            failed.append(r["id"])
            m = {"precision": "MODEL FAILED: degraded on every case"}
        if r.get("bench_skipped"):
            m = {"precision": f"not run: {r['bench_skipped']}"}
        print(
            f"| `{r['id']}` | `{r['ref']}` | {'yes' if r['pulled'] else 'NO'} | `{(r.get('digest') or '-')[:12]}` | "
            f"{m.get('precision', '-')} | {m.get('recall', '-')} | {m.get('gate_accuracy', '-')} | "
            f"{degraded}/{len(b.get('cases', []))} | {m.get('latency_ms_p50', '-')}{' (swap)' if r.get('swap_mb') else ''} | "
            f"{ms.get(r['id'], {}).get('license_class', '?')} |"
        )
    print(
        "\nPull success verifies the runtime tag exists; the `pinned-manifests` artifact holds the manifests "
        "with these digests recorded (`model_matrix.py pin`). "
        "Precision counts model findings against fixtures that list only rule-level expectations, "
        "so extra correct model findings lower it: each one is listed below to be judged "
        "(a real issue the fixture lacks, or a false positive)."
    )
    for r in rows:
        cases = (r.get("bench") or {}).get("cases", [])
        odd = [(c["case"], "unexpected", f) for c in cases for f in c.get("unmatched", [])]
        odd += [(c["case"], "missed", e) for c in cases for e in c.get("missed", [])]
        if not odd or r["id"] in failed:
            continue
        print(f"\n#### `{r['id']}`: {len(odd)} unexpected or missed\n")
        print("| Case | Kind | Path:line | Rule / category | Severity | Confidence | Title |")
        print("|---|---|---|---|---|---|---|")
        for case, kind, f in odd:
            print(
                f"| {case} | {kind} | `{f['path']}:{f['line']}` | {f.get('rule_id') or f.get('category') or '-'} | "
                f"{f.get('severity', '-')} | {f.get('confidence', '-')} | {f.get('title', '-')} |"
            )
    for i in failed:
        print(f"\n**{i}: model failed** (every case degraded to rules only; see its evaluate job log)")
    return 0 if all(r["pulled"] for r in rows) and not failed else 1


DIGEST = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$")


def pin(results_dir: str, registry: str | None = None) -> int:
    """Record full digests from matrix results; never overwrites an existing pin."""
    reg = Path(registry) if registry else ROOT / "models/registry"
    rc = 0
    for f in sorted(Path(results_dir).glob("*/result.json")):
        r = json.loads(f.read_text())
        path = reg / f"{r['id']}.toml"
        m = DIGEST.match(r.get("digest") or "")
        if not r.get("pulled") or not m or not path.exists():
            print(f"{r['id']}: not pinned (pulled={r.get('pulled')}, digest={r.get('digest') or '-'!r})", file=sys.stderr)
            rc = 1
            continue
        text = path.read_text()
        current = tomllib.loads(text).get("integrity", {}).get("digest", "")
        if current:
            same = current.removeprefix("sha256:") == m.group(1)
            print(f"{r['id']}: already pinned{'' if same else ' to a DIFFERENT digest ' + current}", file=sys.stderr)
            rc |= 0 if same else 1
            continue
        path.write_text(re.sub(r'^digest = ""[^\n]*', f'digest = "sha256:{m.group(1)}"', text, count=1, flags=re.M))
        print(f"{r['id']}: pinned sha256:{m.group(1)}")
    return rc


if __name__ == "__main__":
    cmd, *rest = sys.argv[1:] or ["plan"]
    raise SystemExit({"plan": lambda: plan(rest), "report": lambda: report(rest[0]), "pin": lambda: pin(*rest)}[cmd]())
