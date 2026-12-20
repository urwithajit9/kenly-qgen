"""The whole run: collect → plan → draft → verify → draft file. Used by the CLI and the Modal job."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from .collect import Collector
from .generate import draft_all, make_plan
from .llm import LLM
from .models import LEVELS, Verified
from .output import existing_questions, report, to_markdown

log = logging.getLogger(__name__)

# Pool sizes Kenly needs to serve 5 / 8 / 10 questions per attempt.
DEFAULT_TARGETS = {"Beginner": 15, "Expert": 24, "Master": 30}


@dataclass
class Job:
    url: str
    kind: str = "tool"  # tool | domain
    subject: str = ""
    prefix: str = "gen"
    targets: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_TARGETS))
    products: list[str] = field(default_factory=list)  # names a domain question must not need
    existing_markdown: str = ""
    max_pages: int = 500
    delay: float = 1.0
    top_up_rounds: int = 2  # extra drafting rounds for levels still short after verification


@dataclass
class Result:
    markdown: str
    report: dict
    verified: list[Verified]


def run(job: Job, llm: LLM, client: httpx.Client | None = None) -> Result:
    if job.kind not in ("tool", "domain"):
        raise ValueError("kind must be tool or domain")
    subject = job.subject or urlparse(job.url if "://" in job.url else "https://" + job.url).netloc
    col = Collector(job.url, client=client, max_pages=job.max_pages, delay=job.delay).collect()
    log.info("collected %d sections from %d pages via %s", len(col.sections), len(col.pages), col.source)
    if not col.sections:
        raise RuntimeError(f"no readable sections at {job.url} (pages: {len(col.pages)}, refused by robots.txt: {len(col.skipped)})")
    existing = existing_questions(job.existing_markdown) if job.existing_markdown else []
    from .verify import verify_all

    timings: dict[str, float] = {}
    t = time.monotonic()
    plan = make_plan(llm, col.sections, job.targets, job.kind, subject)
    timings["plan_s"] = round(time.monotonic() - t, 1)

    verified: list[Verified] = []
    for round_no in range(1 + job.top_up_rounds):
        if round_no == 0:
            todo = plan
        else:
            # Top up only the levels still short, from the same planned topics.
            short = {lvl: job.targets.get(lvl, 0) - sum(1 for v in verified if v.passed and v.draft.level == lvl) for lvl in LEVELS}
            short = {k: v for k, v in short.items() if v > 0}
            if not short:
                break
            items = [i.model_copy(update={"count": min(6, short[i.level])}) for i in plan.items if i.level in short]
            todo = plan.model_copy(update={"items": items})
            log.info("top-up round %d for %s", round_no, short)
        t = time.monotonic()
        kept = existing + [v.draft.question for v in verified if v.passed]
        drafts = draft_all(llm, todo, col.sections, job.kind, kept)
        timings[f"draft_{round_no}_s"] = round(time.monotonic() - t, 1)
        t = time.monotonic()
        verified += verify_all(llm, drafts, col.sections, col.pages, kept, job.kind, job.products)
        timings[f"verify_{round_no}_s"] = round(time.monotonic() - t, 1)
    rep = report(verified) | {"timings": timings, "source": col.source, "pages": len(col.pages), "sections": len(col.sections), "robots_skipped": len(col.skipped)}
    rep["short_of_target"] = {lvl: max(0, job.targets.get(lvl, 0) - rep["passed_by_level"][lvl]) for lvl in LEVELS}
    md = to_markdown(verified, job.prefix, job.url, job.kind, counts=job.targets)
    return Result(markdown=md, report=rep, verified=verified)
