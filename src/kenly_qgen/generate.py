"""Steps 2 and 3: plan the coverage, then draft questions per planned topic."""
from __future__ import annotations

import logging
from collections import defaultdict

from pydantic import ValidationError

from .llm import LLM, LLMError, parse_json
from .models import LEVELS, Draft, Plan, PlanItem, Section
from .prompts import DRAFT_SCHEMA, DRAFT_SYSTEM, PLAN_SCHEMA, PLAN_SYSTEM, draft_user, plan_user

log = logging.getLogger(__name__)
SECTION_PROMPT_CHARS = 3500  # per section, inside one draft call
MAX_PLAN_SECTIONS = 400


def make_plan(llm: LLM, sections: list[Section], targets: dict[str, int], kind: str, subject: str) -> Plan:
    """Ask for a coverage plan, then repair it: valid ids only, counts scaled to the targets."""
    listing = [(s.id, s.title[:80], " ".join(s.text.split())[:160]) for s in sections[:MAX_PLAN_SECTIONS]]
    raw = parse_json(llm.complete(PLAN_SYSTEM, plan_user(listing, targets, kind, subject), schema=PLAN_SCHEMA, temperature=0.3))
    ids = {s.id for s in sections}
    items: list[PlanItem] = []
    for it in raw.get("items", []) if isinstance(raw, dict) else []:
        try:
            item = PlanItem.model_validate(it)
        except ValidationError:
            continue
        item.section_ids = [i for i in item.section_ids if i in ids][:4]
        if item.section_ids:
            items.append(item)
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


def draft_all(llm: LLM, plan: Plan, sections: list[Section], kind: str, existing: list[str], overdraft: float = 1.4) -> list[Draft]:
    """Draft each plan item. Asks for a few more than needed, since verification drops some."""
    by_id = {s.id: s for s in sections}
    drafts: list[Draft] = []
    per_level: dict[str, int] = defaultdict(int)
    for item in plan.items:
        secs = [by_id[i] for i in item.section_ids if i in by_id]
        want = max(item.count, round(item.count * overdraft))
        user = draft_user(item.topic, item.level, want, [(s.url, s.text[:SECTION_PROMPT_CHARS]) for s in secs], kind, existing + [d.question for d in drafts])
        try:
            raw = parse_json(llm.complete(DRAFT_SYSTEM, user, schema=DRAFT_SCHEMA, temperature=0.6))
        except LLMError as e:
            log.warning("draft failed for %s: %s", item.topic, e)
            continue
        for q in (raw.get("questions", []) if isinstance(raw, dict) else raw if isinstance(raw, list) else []):
            try:
                d = Draft.model_validate({**q, "level": item.level})
            except (ValidationError, TypeError):
                continue
            drafts.append(d)
            per_level[item.level] += 1
    log.info("drafted %s", dict(per_level))
    return drafts
