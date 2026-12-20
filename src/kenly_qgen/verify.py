"""Step 4: verify each draft automatically. A draft that fails any check is not offered for review.

Checks: format, excerpt found word for word, reference resolves to a collected section (the page answered
200 and the anchor exists), an independent second answer agrees, not a near-duplicate, and (domain quizzes)
no product names.
"""
from __future__ import annotations

import difflib
import random
import re

from .llm import LLM, LLMError, parse_json
from .models import Check, Draft, Section, Verified, normalise
from .prompts import CHECK_SCHEMA, CHECK_SYSTEM, check_user

BANNED_OPTIONS = re.compile(r"\b(all|none) of the (above|options)\b|\bboth (a|b|1|2)\b", re.I)


def tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_.\-]{2,}", normalise(text)))


def similarity(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def check_format(d: Draft) -> Check:
    problems = []
    if not 12 <= len(d.question) <= 400:
        problems.append("question length")
    if len({normalise(o) for o in d.options}) != 4:
        problems.append("options repeat")
    if any(not 1 <= len(o) <= 200 for o in d.options):
        problems.append("option length")
    if any(BANNED_OPTIONS.search(o) for o in d.options):
        problems.append('"all/none of the above"')
    if not 20 <= len(d.explanation) <= 600:
        problems.append("explanation length")
    if not d.topics:
        problems.append("no topics")
    lens = sorted(len(o) for o in d.options)
    if len(d.options[d.correct_index]) == lens[-1] and lens[-1] > 2.2 * max(1, lens[-2]):
        problems.append("correct option much longer than the rest")
    return Check(name="format", ok=not problems, detail=", ".join(problems))


def repair_excerpt(d: Draft, s: Section | None, min_ratio: float = 0.9) -> Draft:
    """Models often quote almost exactly (a changed word, dropped punctuation). Find the closest
    passage of the same length in the section; if it is at least `min_ratio` similar, use the
    section's own words, so the excerpt check then compares like with like."""
    if s is None or normalise(d.excerpt) in normalise(s.text):
        return d
    words = s.text.split()
    want = d.excerpt.split()
    n = len(want)
    if n < 4 or not words:
        return d
    target = normalise(d.excerpt)
    best, best_ratio = "", 0.0
    for size in range(max(4, n - 3), n + 4):
        for i in range(0, max(1, len(words) - size + 1)):
            cand = " ".join(words[i : i + size])
            r = difflib.SequenceMatcher(None, target, normalise(cand), autojunk=False).ratio()
            if r > best_ratio:
                best, best_ratio = cand, r
    return d.model_copy(update={"excerpt": best}) if best_ratio >= min_ratio else d


def check_excerpt(d: Draft, s: Section | None) -> Check:
    if s is None:
        return Check(name="excerpt", ok=False, detail="no section")
    ex = normalise(d.excerpt).strip(" .\"'")
    if len(ex) < 20:
        return Check(name="excerpt", ok=False, detail="excerpt too short")
    if len(ex) > 400:
        return Check(name="excerpt", ok=False, detail="excerpt too long")
    ok = ex in normalise(s.text)
    return Check(name="excerpt", ok=ok, detail="" if ok else "excerpt not found in the cited section")


def check_reference(d: Draft, by_url: dict[str, Section], pages: dict[str, int]) -> tuple[Check, Section | None]:
    ref = d.reference.strip()
    s = by_url.get(ref) or by_url.get(ref.rstrip("/"))
    if s is None:
        return Check(name="reference", ok=False, detail=f"not one of the collected sections: {ref}"), None
    status = pages.get(s.page_url, 200)
    if status != 200:
        return Check(name="reference", ok=False, detail=f"page answered {status}"), s
    if "#" in ref and not s.anchor:
        return Check(name="reference", ok=False, detail="anchor not on the page"), s
    return Check(name="reference", ok=True), s


def check_answer(llm: LLM, d: Draft, s: Section | None, seed: int) -> Check:
    """Ask again with only the cited section and the options shuffled; the answers must agree."""
    if s is None:
        return Check(name="second_answer", ok=False, detail="no section")
    order = list(range(4))
    random.Random(seed).shuffle(order)
    shuffled = [d.options[i] for i in order]
    try:
        raw = parse_json(llm.complete(CHECK_SYSTEM, check_user(s.text, d.question, shuffled), schema=CHECK_SCHEMA, temperature=0.0))
        idx = int(raw["answer_index"])
        other = bool(raw.get("another_defensible", False))
    except (LLMError, KeyError, TypeError, ValueError) as e:
        return Check(name="second_answer", ok=False, detail=f"check failed: {e}")
    if idx < 0 or idx > 3:
        return Check(name="second_answer", ok=False, detail="the section supports no option")
    picked = order[idx]
    if picked != d.correct_index:
        return Check(name="second_answer", ok=False, detail=f"second answer chose: {d.options[picked]}")
    if other:
        return Check(name="second_answer", ok=False, detail=f"another option is defensible: {raw.get('reason', '')[:160]}")
    return Check(name="second_answer", ok=True)


def check_neutral(d: Draft, products: list[str]) -> Check:
    text = normalise(d.question + " " + d.options[d.correct_index])
    hits = [p for p in products if re.search(rf"\b{re.escape(p.lower())}\b", text)]
    return Check(name="neutral", ok=not hits, detail=", ".join(hits))


def verify_all(
    llm: LLM,
    drafts: list[Draft],
    sections: list[Section],
    pages: dict[str, int],
    existing: list[str],
    kind: str,
    products: list[str],
    dup_threshold: float = 0.7,
) -> list[Verified]:
    by_url = {s.url: s for s in sections}
    by_url.update({s.page_url: s for s in sections if s.page_url not in by_url})
    kept: list[str] = list(existing)
    out: list[Verified] = []
    for n, d in enumerate(drafts):
        ref, s = check_reference(d, by_url, pages)
        d = repair_excerpt(d, s)
        checks = [check_format(d), ref, check_excerpt(d, s)]
        dup = max((similarity(d.question, q) for q in kept), default=0.0)
        checks.append(Check(name="duplicate", ok=dup < dup_threshold, detail=f"similarity {dup:.2f}" if dup >= dup_threshold else ""))
        if kind == "domain":
            checks.append(check_neutral(d, products))
        # The costly check last, and only for drafts that passed everything else.
        if all(c.ok for c in checks):
            checks.append(check_answer(llm, d, s, seed=n))
        v = Verified(draft=d, section=s, checks=checks)
        if v.passed:
            kept.append(d.question)
        out.append(v)
    return out
