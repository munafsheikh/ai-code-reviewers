# Extending the platform

## Add a rule (deterministic)

1. Add a `[[rules]]` entry to a skill's `skill.toml`:

    | Field | Meaning |
    |---|---|
    | `id` | Unique, like `ABC-123` |
    | `title`, `explanation`, `remediation` | What the reader sees |
    | `severity`, `confidence` | How bad it is, and how sure the rule is |
    | `pattern` | A Python regular expression |
    | `examples.match`, `examples.no_match` | Text that must and must not match |
    | `unless`, `languages` | Optional limits |
    | `scope = "block"` | Optional, for patterns that span several lines |

2. Run `python -m orchestrator validate`. It tests every example, and fails if the rule does not
   behave as declared.
3. Add a [benchmark fixture](#benchmark-fixtures-protected) that shows the rule working on a
   realistic diff. `acr evolve` lists rules without one.

Use `confidence = "high"` only when a match is almost certainly a defect; those findings are
reported as `verified`.

### Confirm candidates with an analyzer (structural questions)

Some questions can be answered from the code's structure: does this call pass `timeout=`? Is this
query an f-string? Is this `$VAR` quoted?

For these, use a broad pattern to find candidates and an analyzer from
`orchestrator/engine/analyzers.py` to check each one:

```toml
pattern = '\.execute(?:many)?\s*\('
analyzer = "python.sql-built-string"
analyzer_fallback = "drop"   # or "keep" (default): what to do when the added lines do not parse
```

The analyzer reads the added lines around the candidate, then decides:

| Answer | Result |
|---|---|
| Confirmed | Reported at `high` confidence, as `verified` |
| Rejected | Dropped |
| Cannot tell | Follows `analyzer_fallback` |

Examples go through the analyzer too, so an example can span several lines:
`"r = requests.post(\n    url,\n)"`.

An analyzer uses only the standard library and never runs the reviewed code. It needs unit tests
in `tests/unit/test_analyzers.py`.

For questions about structure, prefer an analyzer to a model. In
[the tiny-verify experiment](../../benchmarks/experiments/tiny-verify/README.md), analyzers scored
F1 1.0. Models of 135M–1.5B parameters scored 0.0–0.68.

## Add a companion rule (diff-level)

A normal rule reads one added line at a time. A companion rule reads the whole diff. It says: *if
this file changed, that file should change too*.

A `[[companions]]` entry fires when:

1. a changed file matches `when`;
2. an added line in it matches `pattern`, if you set one;
3. **no** changed file matches `requires`.

It has the same descriptive fields as a rule. Its examples are `examples.flag` and
`examples.pass`. Each one is a small simulated diff: `{files = [...], line = "..."}`. The skill's
`exclude_globs` apply only to the files that trigger the rule.

The skill `documentation.sync` (`DOC-001`…`DOC-004`) works this way. It blocks changes that affect
users but come without a README, docs or CHANGELOG change. Tests and version updates (`uses:`,
`FROM`, `image:`) do not trigger it.

## Add an expectation (document-level)

A normal rule finds something that is there. An expectation finds something that is **missing**.

An `[[expects]]` entry reads each matching file as one document, and fires when `pattern` is not
found:

- `when` (optional) limits it to matching documents, such as issues labelled `bug`.
- `unless` (optional) skips documents.
- `examples.flag` and `examples.pass` are whole documents.

It has the same descriptive fields as a rule. The finding points at the first line of the document.

## Lifecycle artifacts

The reviewer can also read work items that are not code, such as issues. It treats each one as an
added file whose path starts with `@`.

For example, `acr review --issue` turns a GitHub issue into `@issue/<number>`. The text is a
`# title` line, then `Labels:` and `Issue:` lines, a blank line and the body. Findings link to the
issue, and `location.anchor` holds the nearest heading.

A skill reads these items only if one of its `file_globs` starts with `@`. The skill
`refinement.issue` uses `@issue/*`. A code skill with `*` never reads an issue.

In the coverage report, their kind is `artifact`. Each needs a check from its own category, which
is `refinement` for issues.

## Categories and coverage

Every skill has one category:

| Files | Categories |
|---|---|
| Code | `security`, `code-quality`, `architecture`, `performance`, `maintainability`, `testing` |
| Documentation (`*.md`, `*.rst`, `*.adoc`, `docs/*`) | `documentation` |

Two skills cover documentation:

- `documentation.sync`: the code changed but the docs did not.
- `documentation.content`: problems inside the docs. These are placeholders (`DOC-101`), conflict
  markers (`DOC-102`), paths from someone's machine (`DOC-103`) and insecure links (`DOC-104`). A
  model prompt also looks for docs that contradict the code.

**Coverage.** Each review records in `run.coverage` which categories really checked each file. A
documentation file needs a `documentation` check. Any other file needs a code check.

With `[gate] require_coverage = true` (in `default` and `strict`), a file that nothing checked
blocks the review. So a missing category or an unknown file type cannot pass unnoticed. When you
add a skill, aim for a file type or category that is not covered yet.

## Add a skill

1. Create `skills/<area>/<name>/skill.toml` (`acr.skill/v1`, see [schemas](../generated/schemas.md)).
2. Add rules, a prompt, or both.
3. Set `tier` to the model size its prompt needs: `"small"`, `"large"`, or `"none"` for rules only.
4. In `prompt.md`, describe *what to look for*. The engine adds the output format and the protection
   against prompt injection.
5. Select the skill in a profile: `skills = ["<id>" | "<glob>"]`.

## Add a model

1. Add `models/registry/<id>.toml` (`acr.model/v1`) with its source, license, context limit,
   resources and capabilities. Set `status = "candidate"`.
2. On a runtime you trust, run `acr models verify --pin` to record its digest.
3. Run `acr bench --profile balanced --gate` with the model.
4. Change the status to `approved` in a reviewed PR.

Never add model weights to Git.

## Add a wrapper

See [wrappers/custom/README.md](../../wrappers/custom/README.md). Contract tests live in
`tests/contract/test_wrappers.py`.

## Add a change classifier

1. Create `classifiers/<id>/classifier.toml` (`acr.classifier/v1`). Declare every label with a
   `default` and an `on_failure` that errs towards more scrutiny.
2. Give each rule `examples.match`/`no_match` (line rules) or `examples.paths`/`not_paths`
   (path rules); `acr validate` runs them.
3. Add cases to `benchmarks/classifiers/*.toml` (`diff`, optional `coverage_before`/`coverage_after`,
   `[expect]` flat labels). `acr labels bench --gate` needs every bool label expected both ways.
4. Logic a rule can't express goes in an engine in `orchestrator/engine/classifiers.py`
   (`ENGINES`), named by the manifest's `engine`.
5. Regenerate the docs: `python -m orchestrator docs generate` (catalog in `docs/generated/classifiers.md`).

## Benchmark fixtures (protected)

Each folder `benchmarks/fixtures/<case>/` holds three files:

- `diff.patch`: the change.
- `expected.json`: the findings to expect (`path`, `line`, and `rule_id` or `category`).
- `case.toml`: a `description` and the `expected_gate`.

After you add or change one, run `python -m orchestrator bench --update-manifest`. CI rejects the
change if `MANIFEST.sha256` is out of date. An owner must review changes in this folder.

## Local workflow

```bash
docker compose run --rm dev ci      # validate, lint, tests + coverage gate, docs check, benchmark gate
docker compose run --rm dev shell   # shell inside the toolbox
docker compose run --rm dev e2e     # compose stack with fake runtime
docker compose run --rm dev docs    # regenerate docs/generated after changing skills/models/profiles/CLI
```

<sub>For AI coding agents: [agent guide](../../AGENTS.md).</sub>
