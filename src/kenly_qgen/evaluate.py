"""Measure the checks against drafts a person has labelled good, fix or wrong.

    kenly-qgen eval evals/evnx-docs-2026-12-20.jsonl                   # cheap checks only, offline
    kenly-qgen eval evals/evnx-docs-2026-12-20.jsonl --site https://docs.evnx.dev --llm-url …

Each line: {"id", "label": "good"|"fix"|"wrong", "why", "draft": {…Draft fields…}}.
Precision is the share of passed drafts labelled good; that's the number to raise without letting
"good kept" fall. Every change to the checks or prompts should be run against this file first.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .llm import LLM
from .models import Check, Draft, Verified
from .verify import check_format, check_literal, check_stable, verify_all


@dataclass
class Labelled:
    id: str
    label: str
    why: str
    draft: Draft


def load(path: str | Path) -> list[Labelled]:
    out = []
    for line in Path(path).read_text().splitlines():
        if line.strip():
            o = json.loads(line)
            out.append(Labelled(o["id"], o["label"], o.get("why", ""), Draft.model_validate(o["draft"])))
    return out


def cheap(items: list[Labelled]) -> list[Verified]:
    """The checks that need neither the site nor the model."""
    return [Verified(draft=i.draft, section=None, checks=[check_format(i.draft), check_literal(i.draft), check_stable(i.draft)]) for i in items]


def full(items: list[Labelled], llm: LLM, sections, pages) -> list[Verified]:
    return verify_all(llm, [i.draft for i in items], sections, pages, existing=[], kind="tool", products=[])


def score(items: list[Labelled], verified: list[Verified]) -> dict:
    rows = []
    by = {"good": [0, 0], "fix": [0, 0], "wrong": [0, 0]}  # label -> [passed, total]
    for i, v in zip(items, verified):
        by[i.label][1] += 1
        by[i.label][0] += int(v.passed)
        rows.append({"id": i.id, "label": i.label, "passed": v.passed, "failed": [f"{c.name}: {c.detail}" if c.detail else c.name for c in v.failures]})
    passed = sum(p for p, _ in by.values())
    good_passed = by["good"][0]

    def pct(a: int, b: int) -> float | None:
        return round(100 * a / b, 1) if b else None

    return {
        "precision_pct": pct(good_passed, passed),  # passed drafts that are good
        "good_kept_pct": pct(by["good"][0], by["good"][1]),
        "fix_caught_pct": pct(by["fix"][1] - by["fix"][0], by["fix"][1]),
        "wrong_caught_pct": pct(by["wrong"][1] - by["wrong"][0], by["wrong"][1]),
        "counts": {k: {"passed": p, "total": t} for k, (p, t) in by.items()},
        "rows": rows,
    }


def run_eval(path: str | Path, llm: LLM | None = None, site: str | None = None, client=None, cache=None) -> dict:
    items = load(path)
    if llm is None or site is None:
        return {"mode": "cheap", **score(items, cheap(items))}
    from .collect import Collector

    col = Collector(site, client=client, cache=cache).collect()
    return {"mode": "full", **score(items, full(items, llm, col.sections, col.pages))}


__all__ = ["Check", "load", "run_eval", "score"]
