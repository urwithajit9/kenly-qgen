"""Step 4: verify each draft automatically. A draft that fails any check is not offered for review.

Cheap checks first, for every draft:
  format · reference (the page answered 200, the anchor exists) · excerpt (found word for word) ·
  literal (every flag, number, file name and id in the correct option is in the excerpt) ·
  stable (no counts, versions or dates unless the question is about them) · neutral (domain quizzes) ·
  duplicate (not a near-copy of an existing or already kept question).
Then the model checks, side by side, only for drafts that passed the cheap ones:
  second_answer (answered again from the whole section with the options shuffled),
  evidence (answered from the excerpt alone, twice with different orders; the explanation must agree) and
  rivals (no wrong option is made right by the related sections elsewhere in the docs; the level fits).
"""
from __future__ import annotations

import difflib
import random
import re

from collections.abc import Callable
from urllib.parse import unquote

from .llm import LLM, LLMError, parse_json
from .models import Check, Draft, Section, Verified, normalise
from .parallel import pmap
from .prompts import (
    CHECK_SCHEMA,
    CHECK_SYSTEM,
    EVIDENCE_SCHEMA,
    EVIDENCE_SYSTEM,
    RIVAL_SCHEMA,
    RIVAL_SYSTEM,
    check_user,
    evidence_user,
    rival_user,
)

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
    s = by_url.get(ref) or by_url.get(ref.rstrip("/")) or by_url.get(unquote(ref))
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


# Literal tokens in an answer: `code`, --flags, -f, file-like names (.env, a/b, a_b), numbers.
CODE_SPAN = re.compile(r"`([^`]+)`")
FLAG = re.compile(r"(?<![\w-])--?[a-zA-Z][\w-]*")
FILEISH = re.compile(r"(?<![\w])(?:\.[\w][\w.\-]*|[\w\-]+(?:[./_][\w\-]+)+)")
NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)*(?![\w])")


def _plain(text: str) -> str:
    """Normalise for literal matching. Docs sites sometimes turn `--` into an em or en dash, even in code."""
    t = normalise(text)
    return re.sub(r"[\u2014\u2013]", "--", t)


def literals(option: str) -> list[str]:
    found: list[str] = []
    for span in CODE_SPAN.findall(option):
        found.append(span.strip())
    bare = CODE_SPAN.sub(" ", option)
    for rx in (FLAG, FILEISH, NUMBER):
        found += [m.group(0) for m in rx.finditer(bare)]
    return [f for f in dict.fromkeys(found) if len(f) >= 1]


def check_literal(d: Draft) -> Check:
    """Every command, flag, file name, id and number in the correct option must be in the excerpt:
    a draft that names `t3_modern` or 'exit code 2' must be able to point at those words."""
    ex = _plain(d.excerpt)
    missing = []
    for lit in literals(d.options[d.correct_index]):
        want = _plain(lit)
        if want and want not in ex:
            # A code span may hold a whole command; accept it when each of its words is in the excerpt.
            words = [w for w in re.split(r"\s+", want) if w]
            if len(words) > 1 and all(w in ex for w in words):
                continue
            missing.append(lit)
    return Check(name="literal", ok=not missing, detail=("not in the excerpt: " + ", ".join(missing[:4])) if missing else "")


COUNT_FACT = re.compile(r"\b(\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+(checks?|steps?|commands?|options?|ways?|modes?|rules?|formats?|files?|flags?|sections?|subcommands?|providers?|destinations?|categories|types?)\b", re.I)
VERSION = re.compile(r"\bv?\d+\.\d+(?:\.\d+)?\b")
DATE = re.compile(r"\b(19|20)\d{2}\b")


def check_stable(d: Draft) -> Check:
    """Counts, versions and dates go stale with the next release; reject them in the correct option
    unless the question itself is about that number."""
    answer = d.options[d.correct_index]
    q = d.question.lower()
    problems = []
    if COUNT_FACT.search(answer) and not re.search(r"\bhow many\b", q):
        problems.append("a count")
    if VERSION.search(answer) and "version" not in q:
        problems.append("a version number")
    if DATE.search(answer) and not re.search(r"\b(year|when|date)\b", q):
        problems.append("a year")
    return Check(name="stable", ok=not problems, detail=("the answer depends on " + " and ".join(problems)) if problems else "")


def check_evidence(llm: LLM, d: Draft, seed: int, rounds: int = 2) -> Check:
    """Answer from the excerpt alone, `rounds` times with the options in different orders. Every round
    must pick the marked option, and the explanation must agree with it. This is what catches a draft
    whose quote is real but doesn't say what the marked answer claims."""
    for r in range(rounds):
        order = list(range(4))
        random.Random(seed * 101 + r + 7).shuffle(order)
        shuffled = [d.options[i] for i in order]
        try:
            raw = parse_json(llm.complete(EVIDENCE_SYSTEM, evidence_user(d.excerpt, d.question, shuffled, d.explanation), schema=EVIDENCE_SCHEMA, temperature=0.0))
            idx = int(raw["answer_index"])
            agrees = bool(raw.get("explanation_agrees", False))
        except (LLMError, KeyError, TypeError, ValueError) as e:
            return Check(name="evidence", ok=False, detail=f"check failed: {e}")
        if idx < 0 or idx > 3:
            return Check(name="evidence", ok=False, detail="the excerpt does not settle the question")
        if order[idx] != d.correct_index:
            return Check(name="evidence", ok=False, detail=f"from the excerpt alone: {d.options[order[idx]]}")
        if not agrees:
            return Check(name="evidence", ok=False, detail="the explanation does not match the marked option")
    return Check(name="evidence", ok=True)


LEVEL_RANK = {"Beginner": 0, "Expert": 1, "Master": 2}
RIVAL_SECTIONS = 4
RIVAL_CHARS = 1500
WORD = re.compile(r"[a-z0-9][a-z0-9_.\-]{1,}")
STOP = {"the", "and", "for", "with", "how", "what", "when", "which", "your", "you", "use", "using", "from", "into", "that", "this", "are", "its", "does", "can", "not"}


def _words(text: str) -> set[str]:
    return {w for w in WORD.findall(_plain(text)) if w not in STOP}


def related_sections(d: Draft, sections: list[Section], cited: Section | None, k: int = RIVAL_SECTIONS) -> list[Section]:
    """The sections most likely to make a wrong option right: word overlap with the question and the
    wrong options (no model, no index; a site has at most a few thousand sections)."""
    want = _words(d.question + " " + " ".join(o for i, o in enumerate(d.options) if i != d.correct_index))
    if not want:
        return [cited] if cited else []
    scored = sorted(((len(want & _words(s.title + " " + s.text[:3000])), n, s) for n, s in enumerate(sections)), reverse=True)
    out = [s for score, _, s in scored[:k] if score > 0]
    if cited and cited not in out:
        out = [cited] + out[: k - 1]
    return out


def check_rivals(llm: LLM, d: Draft, sections: list[Section], cited: Section | None) -> Check:
    """Wrong options must be wrong across the docs, not only in the cited section (`evnx help` also lists
    commands; `evnx init` also writes .gitignore rules). The same call says which level the question fits;
    a Beginner draft judged Master, or the reverse, is dropped."""
    secs = related_sections(d, sections, cited)
    wrong = [(i, o) for i, o in enumerate(d.options) if i != d.correct_index]
    try:
        raw = parse_json(llm.complete(RIVAL_SYSTEM, rival_user([(s.url, s.text[:RIVAL_CHARS]) for s in secs], d.question, d.options[d.correct_index], wrong), schema=RIVAL_SCHEMA, temperature=0.0))
        also = [int(i) for i in raw.get("also_correct", []) if int(i) != d.correct_index and 0 <= int(i) <= 3]
        level = str(raw.get("level", d.level))
    except (LLMError, KeyError, TypeError, ValueError) as e:
        return Check(name="rivals", ok=False, detail=f"check failed: {e}")
    if also:
        return Check(name="rivals", ok=False, detail="also correct per the docs: " + "; ".join(d.options[i] for i in also[:2]))
    if level in LEVEL_RANK and abs(LEVEL_RANK[level] - LEVEL_RANK[d.level]) >= 2:
        return Check(name="rivals", ok=False, detail=f"reads as {level}, not {d.level}")
    return Check(name="rivals", ok=True)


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
    on_done: Callable[[int], None] | None = None,
) -> list[Verified]:
    by_url = {s.url: s for s in sections}
    by_url.update({unquote(s.url): s for s in sections if unquote(s.url) not in by_url})  # a model may decode %20
    by_url.update({s.page_url: s for s in sections if s.page_url not in by_url})

    # 1. Cheap checks, in order, for every draft.
    staged: list[tuple[Draft, Section | None, list[Check]]] = []
    for d in drafts:
        ref, s = check_reference(d, by_url, pages)
        d = repair_excerpt(d, s)
        checks = [check_format(d), ref, check_excerpt(d, s), check_literal(d), check_stable(d)]
        if kind == "domain":
            checks.append(check_neutral(d, products))
        staged.append((d, s, checks))

    # 2. Skip the model for drafts that already failed, or copy an existing question.
    def dup_of(d: Draft, against: list[str]) -> float:
        return max((similarity(d.question, q) for q in against), default=0.0)

    # A near-copy of an earlier candidate is skipped too: the model needn't check the same question twice.
    todo: list[int] = []
    candidates: list[str] = list(existing)
    for n, (d, _, c) in enumerate(staged):
        if all(x.ok for x in c) and dup_of(d, candidates) < dup_threshold:
            todo.append(n)
            candidates.append(d.question)

    # 3. The model checks, side by side.
    def model_checks(n: int) -> list[Check]:
        d, s, _ = staged[n]
        first = check_answer(llm, d, s, seed=n)
        if not first.ok:
            return [first]
        ev = check_evidence(llm, d, seed=n)
        if not ev.ok:
            return [first, ev]
        return [first, ev, check_rivals(llm, d, sections, s)]

    results = dict(zip(todo, pmap(model_checks, todo, on_done=on_done)))

    # 4. Duplicates in order: a draft may not repeat an existing question or one kept before it.
    kept: list[str] = list(existing)
    out: list[Verified] = []
    for n, (d, s, checks) in enumerate(staged):
        dup = dup_of(d, kept)
        checks = checks + [Check(name="duplicate", ok=dup < dup_threshold, detail=f"similarity {dup:.2f}" if dup >= dup_threshold else "")]
        checks += results.get(n, [])
        v = Verified(draft=d, section=s, checks=checks)
        if v.passed and n in results:
            kept.append(d.question)
        elif n not in results and all(c.ok for c in checks):
            # Never offer a draft the model didn't check.
            v = Verified(draft=d, section=s, checks=checks + [Check(name="second_answer", ok=False, detail="not checked")])
        out.append(v)
    return out
