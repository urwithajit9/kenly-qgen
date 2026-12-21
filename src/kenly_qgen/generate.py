"""Steps 2 and 3: plan the coverage, then draft questions per planned topic."""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Callable

from pydantic import ValidationError

from .llm import LLM, LLMError, parse_json
from .models import LEVELS, Draft, Plan, PlanItem, Section
from .parallel import pmap
from .prompts import DRAFT_SCHEMA, DRAFT_SYSTEM, PLAN_SCHEMA, PLAN_SYSTEM, draft_user, plan_user

log = logging.getLogger(__name__)
SECTION_PROMPT_CHARS = 3500  # per section, inside one draft call
PAGE_HEADINGS_CHARS = 300  # per page, in the plan listing
SECTIONS_PER_ITEM = 4
WORD = re.compile(r"[a-z0-9][a-z0-9_.\-]{1,}")
STOP = {"the", "and", "for", "with", "how", "what", "when", "your", "you", "use", "using", "from", "into", "that", "this", "are", "its"}


def pages_of(sections: list[Section]) -> list[tuple[str, str, list[Section]]]:
    """Sections grouped by page, in reading order: (page id, page title, sections)."""
    order: dict[str, list[Section]] = {}
    for s in sections:
        order.setdefault(s.page_url, []).append(s)
    out = []
    for n, (url, secs) in enumerate(order.items(), 1):
        title = secs[0].title if len(secs) == 1 else (secs[0].title or url)
        out.append((f"p{n}", title, secs))
    return out


def _words(text: str) -> set[str]:
    return {w for w in WORD.findall(text.lower()) if w not in STOP}


def pick_sections(topic: str, secs: list[Section], k: int = SECTIONS_PER_ITEM) -> list[Section]:
    """The sections of the chosen pages that best match the topic (word overlap on title and text)."""
    want = _words(topic)
    if not want:
        return secs[:k]

    def score(s: Section) -> float:
        title, text = _words(s.title), _words(s.text[:2000])
        return 3 * len(want & title) + len(want & text) / (1 + len(text) ** 0.5 / 10)

    ranked = sorted(secs, key=score, reverse=True)
    best = [s for s in ranked if score(s) > 0][:k]
    return best or secs[:k]


def make_plan(llm: LLM, sections: list[Section], targets: dict[str, int], kind: str, subject: str) -> Plan:
    """Plan over every page (headings only, so a big site still fits), then pick each item's sections.

    The old plan listed the first 400 sections with the start of their text: later pages were never
    seen, and the planner chose topics from a few words. Pages with headings cover the whole site in
    fewer tokens, and the sections for each topic are then matched on the full text."""
    pages = pages_of(sections)
    listing = [(pid, title[:80], "; ".join(dict.fromkeys(s.title for s in secs))[:PAGE_HEADINGS_CHARS]) for pid, title, secs in pages]
    raw = parse_json(llm.complete(PLAN_SYSTEM, plan_user(listing, targets, kind, subject), schema=PLAN_SCHEMA, temperature=0.3))
    by_page = {pid: secs for pid, _, secs in pages}
    items: list[PlanItem] = []
    for it in raw.get("items", []) if isinstance(raw, dict) else []:
        try:
            level, topic, count = it["level"], str(it["topic"]), int(it["count"])
            page_ids = [p for p in it.get("page_ids", []) if p in by_page][:3]
        except (KeyError, TypeError, ValueError):
            continue
        if not page_ids:
            continue
        candidates = [s for p in page_ids for s in by_page[p]]
        chosen = pick_sections(topic, candidates)
        try:
            items.append(PlanItem(level=level, topic=topic, section_ids=[s.id for s in chosen], count=max(1, min(12, count))))
        except ValidationError:
            continue
    return Plan(items=rebalance(items, targets, sections))


def rebalance(items: list[PlanItem], targets: dict[str, int], sections: list[Section]) -> list[PlanItem]:
    """Scale each level's counts to its target; add a fallback item when the model planned none for a level."""
    out: list[PlanItem] = []
    for level in LEVELS:
        want = targets.get(level, 0)
        if want <= 0:
            continue
        mine = [i for i in items if i.level == level]
        if not mine:
            # Spread over sections the model did not use, a few at a time.
            pool = [s.id for s in sections] or []
            chunks = [pool[i : i + 3] for i in range(0, len(pool), 3)][: max(1, want // 3)]
            mine = [PlanItem(level=level, topic=f"{level.lower()} topics", section_ids=c, count=1) for c in chunks if c]
        total = sum(i.count for i in mine) or 1
        scaled = [max(1, round(i.count * want / total)) for i in mine]
        # Fix rounding so the level adds up exactly.
        k = 0
        while sum(scaled) != want and mine:
            idx = k % len(scaled)
            if sum(scaled) > want and scaled[idx] > 1:
                scaled[idx] -= 1
            elif sum(scaled) < want:
                scaled[idx] += 1
            k += 1
            if k > 10_000:
                break
        for i, n in zip(mine, scaled):
            while n > 0:  # keep each call small: at most 6 questions per request
                take = min(6, n)
                out.append(i.model_copy(update={"count": take}))
                n -= take
    return out


def draft_all(
    llm: LLM,
    plan: Plan,
    sections: list[Section],
    kind: str,
    existing: list[str],
    overdraft: float = 2.0,
    on_done: Callable[[int], None] | None = None,
) -> list[Draft]:
    """Draft each plan item, several at once. Asks for more than needed, since verification drops some.
    Items run in parallel, so they can't see each other's drafts; the duplicate check catches overlaps."""
    by_id = {s.id: s for s in sections}

    def one(item: PlanItem) -> list[Draft]:
        secs = [by_id[i] for i in item.section_ids if i in by_id]
        want = max(item.count, round(item.count * overdraft))
        user = draft_user(item.topic, item.level, want, [(s.url, s.text[:SECTION_PROMPT_CHARS]) for s in secs], kind, existing)
        try:
            raw = parse_json(llm.complete(DRAFT_SYSTEM, user, schema=DRAFT_SCHEMA, temperature=0.6))
        except LLMError as e:
            log.warning("draft failed for %s: %s", item.topic, e)
            return []
        out = []
        for q in (raw.get("questions", []) if isinstance(raw, dict) else raw if isinstance(raw, list) else []):
            try:
                out.append(Draft.model_validate({**q, "level": item.level}))
            except (ValidationError, TypeError):
                continue
        return out

    drafts = [d for batch in pmap(one, plan.items, on_done=on_done) for d in batch]
    per_level: dict[str, int] = defaultdict(int)
    for d in drafts:
        per_level[d.level] += 1
    log.info("drafted %s", dict(per_level))
    return drafts
