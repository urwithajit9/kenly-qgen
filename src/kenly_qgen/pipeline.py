"""The whole run: collect → plan → draft → verify → draft file. Used by the CLI and the Modal job."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from .collect import Collector, CrawlCache
from .generate import draft_all, make_plan
from .llm import LLM, LLMError
from .models import LEVELS, Verified
from .output import existing_questions, report, to_markdown
from .progress import Progress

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
    fresh: bool = False  # ignore the saved copy of the site and read every page again


@dataclass
class Result:
    markdown: str
    report: dict
    verified: list[Verified]


def warm_up(llm: LLM, progress: Progress) -> threading.Thread:
    """Start the GPU while the site is being read: a cold start takes minutes, and so does the crawl."""

    def go() -> None:
        progress.step("model", "active", note="starting")
        t = time.monotonic()
        try:
            llm.complete("Reply with the word ok.", "ok", temperature=0.0)
            progress.step("model", "done", note=f"ready in {time.monotonic() - t:.0f} s")
        except LLMError:
            progress.step("model", "done", note="slow to start; continuing")

    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th


def run(
    job: Job,
    llm: LLM,
    client: httpx.Client | None = None,
    progress: Progress | None = None,
    cache: CrawlCache | None = None,
    warm: bool = True,
) -> Result:
    if job.kind not in ("tool", "domain"):
        raise ValueError("kind must be tool or domain")
    progress = progress or Progress()
    subject = job.subject or urlparse(job.url if "://" in job.url else "https://" + job.url).netloc
    timings: dict[str, float] = {}
    warmer = warm_up(llm, progress) if warm else None

    t = time.monotonic()
    progress.step("collect", "active")
    col = Collector(
        job.url, client=client, max_pages=job.max_pages, delay=job.delay, cache=cache, fresh=job.fresh,
        on_page=lambda done, total: progress.step("collect", "active", done=done, total=total),
    ).collect()
    timings["collect_s"] = round(time.monotonic() - t, 1)
    log.info("collected %d sections from %d pages via %s", len(col.sections), len(col.pages), col.source)
    progress.step("collect", "done", done=len(col.pages), total=len(col.pages), note=f"{len(col.sections)} sections" + (f", {col.from_cache} unchanged since the last run" if col.from_cache else ""))
    if not col.sections:
        raise RuntimeError(f"no readable sections at {job.url} (pages: {len(col.pages)}, refused by robots.txt: {len(col.skipped)})")
    existing = existing_questions(job.existing_markdown) if job.existing_markdown else []
    from .verify import verify_all

    if warmer is not None:
        t = time.monotonic()
        warmer.join()
        timings["model_wait_s"] = round(time.monotonic() - t, 1)
    else:
        progress.step("model", "done")

    t = time.monotonic()
    progress.step("plan", "active")
    plan = make_plan(llm, col.sections, job.targets, job.kind, subject)
    timings["plan_s"] = round(time.monotonic() - t, 1)
    progress.step("plan", "done", note=f"{len(plan.items)} topics")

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
        note = "" if round_no == 0 else f"top-up round {round_no}"
        t = time.monotonic()
        kept = existing + [v.draft.question for v in verified if v.passed]
        n_items = len(todo.items)
        progress.step("draft", "active", done=0, total=n_items, note=note)
        drafts = draft_all(llm, todo, col.sections, job.kind, kept, on_done=lambda k: progress.step("draft", "active", done=k, total=n_items))
        timings[f"draft_{round_no}_s"] = round(time.monotonic() - t, 1)
        progress.step("draft", "done" if round_no == job.top_up_rounds else "active", done=n_items, total=n_items, note=f"{len(drafts)} drafted" + (f" ({note})" if note else ""))
        t = time.monotonic()
        progress.step("verify", "active", done=0, total=len(drafts), note=note)
        new = verify_all(llm, drafts, col.sections, col.pages, kept, job.kind, job.products, on_done=lambda k: progress.step("verify", "active", done=k))
        verified += new
        timings[f"verify_{round_no}_s"] = round(time.monotonic() - t, 1)
        progress.step("verify", "active", done=len(drafts), total=len(drafts), note=f"{sum(v.passed for v in verified)} kept so far")
    progress.step("draft", "done")
    progress.step("verify", "done", note=f"{sum(v.passed for v in verified)} of {len(verified)} kept")
    rep = report(verified) | {
        "timings": timings,
        "source": col.source,
        "pages": len(col.pages),
        "pages_from_cache": col.from_cache,
        "sections": len(col.sections),
        "robots_skipped": len(col.skipped),
    }
    rep["short_of_target"] = {lvl: max(0, job.targets.get(lvl, 0) - rep["passed_by_level"][lvl]) for lvl in LEVELS}
    md = to_markdown(verified, job.prefix, job.url, job.kind, counts=job.targets)
    return Result(markdown=md, report=rep, verified=verified)
