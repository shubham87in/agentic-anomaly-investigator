"""SOP retrieval. SOPs are Markdown runbooks with YAML front matter, written by humans."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class SOP:
    name: str
    metrics: tuple[str, ...]
    dimensions: tuple[str, ...]
    min_pct_change: float
    body: str


def load_sops(folder: Path) -> list[SOP]:
    sops = []
    for path in sorted(folder.glob("*.md")):
        text = path.read_text()
        match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
        if not match:
            continue
        meta = yaml.safe_load(match.group(1))
        sops.append(
            SOP(
                name=path.stem,
                metrics=tuple(meta["metrics"]),
                dimensions=tuple(meta["dimensions"]),
                min_pct_change=float(meta.get("min_pct_change", 5.0)),
                body=match.group(2).strip(),
            )
        )
    return sops


def retrieve(sops: list[SOP], metric: str, question: str) -> SOP | None:
    """Exact metric match first; otherwise best keyword overlap with the question."""
    exact = [s for s in sops if metric in s.metrics]
    if exact:
        return exact[0]
    words = set(re.findall(r"\w+", question.lower()))
    scored = sorted(sops, key=lambda s: len(words & set(re.findall(r"\w+", s.body.lower()))), reverse=True)
    return scored[0] if scored else None
