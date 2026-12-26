"""Operator review instructions: team guidance added to every model review at run time.

Sources, in order (all optional, all combined):
  1. ``*.md`` / ``*.txt`` files, sorted by name (``README*`` ignored), from the image
     (``COPY team.md /usr/local/share/acr/instructions.d/``) and then from the mounted folder
     ``$ACR_INSTRUCTIONS_DIR`` (default ``/etc/acr/instructions.d``). A mount never hides the image's.
  2. ``--instructions FILE`` (repeatable) on ``acr review``.
  3. ``$ACR_INSTRUCTIONS``: inline text, e.g. set by a CI job.

Instructions come from whoever configures the review (trusted), unlike the diff (untrusted):
they are placed in the system prompt, outside the data fence, and can never override the
security rules. Deterministic rules ignore them. Each source is recorded in the result by
name, size and SHA-256 so a review can be traced to the exact guidance it used.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from orchestrator import config as cfg

MAX_CHARS = 8000
SUFFIXES = (".md", ".txt")


@dataclass
class Instructions:
    text: str = ""
    sources: list[dict] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.text.strip())


def _part(source: str, body: str) -> tuple[str, dict]:
    body = body.strip()
    return body, {"source": source, "chars": len(body), "sha256": hashlib.sha256(body.encode()).hexdigest()}


def load(files: list[str] | None = None, env: dict[str, str] | None = None, agent: tuple[str, str] | None = None) -> Instructions:
    """`agent` is (name, prompt): an agent's guidance comes first, the team's after it."""
    env = os.environ if env is None else env
    parts: list[tuple[str, dict]] = [_part(*agent)] if agent else []
    image = Path(cfg.IMAGE_ROOT) / "instructions.d"
    mount = Path(env.get("ACR_INSTRUCTIONS_DIR") or Path(cfg.MOUNT_ROOT) / "instructions.d")
    for d in dict.fromkeys((image, mount)):
        for p in sorted(d.iterdir()) if d.is_dir() else []:
            if p.is_file() and p.suffix.lower() in SUFFIXES and not p.name.lower().startswith("readme"):
                parts.append(_part(str(p), p.read_text(encoding="utf-8")))
    for f in files or []:
        parts.append(_part(f, Path(f).read_text(encoding="utf-8")))
    if env.get("ACR_INSTRUCTIONS", "").strip():
        parts.append(_part("$ACR_INSTRUCTIONS", env["ACR_INSTRUCTIONS"]))
    parts = [(b, meta) for b, meta in parts if b]
    text = "\n\n".join(b for b, _ in parts)
    sources = [meta for _, meta in parts]
    if len(text) > MAX_CHARS:  # bounded: instructions must not crowd out the diff
        text = text[:MAX_CHARS] + "\n[instructions truncated]"
        for s in sources:
            s["truncated"] = True
    return Instructions(text=text, sources=sources)
