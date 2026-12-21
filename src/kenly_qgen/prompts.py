"""Prompts and JSON schemas. The rules mirror the style guide of Kenly's hand-written questions."""
from __future__ import annotations

LEVEL_GUIDE = """Levels:
- Beginner: what a tool or concept is for, the first commands, basic terms. Answerable after the getting-started pages.
- Expert: everyday use, options and flags, common mistakes, how parts fit together.
- Master: edge cases, trade-offs, failure modes, security consequences, choosing between approaches."""

PLAN_SYSTEM = f"""You plan a multiple-choice quiz from a documentation site.
You get every page, with its headings. Spread the questions across pages and topics so they do not bunch
on one page (for example the install page). Each plan item names one topic, its level, the ids of the
pages (1-3) that cover it, and how many questions to write. Only use page ids from the list you are given.
{LEVEL_GUIDE}"""

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "level": {"type": "string", "enum": ["Beginner", "Expert", "Master"]},
                    "topic": {"type": "string"},
                    "page_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3},
                    "count": {"type": "integer", "minimum": 1, "maximum": 12},
                },
                "required": ["level", "topic", "page_ids", "count"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}

DRAFT_RULES = """Work evidence first: pick one sentence in a section that states a fact, then write the question
so that this sentence alone proves the correct option. That sentence is the "excerpt".

Rules for every question:
- Exactly four options and exactly one clearly correct option.
- Wrong options are plausible: real commands, flags, terms or behaviours from the same area, never silly or made up to look wrong.
- No "all of the above", "none of the above" or "both A and B".
- Do not hint at the answer through length or wording; options have similar length and form.
- The question stands alone: no "according to this page" or "in the text above".
- The explanation (1–2 sentences) says why the answer is right, in your own words. Never copy sentences from the docs.
- "reference" is the URL of the one section that supports the answer, copied exactly from the list.
- "excerpt" is a short exact quote (8–40 words) from that section that proves the answer. Copy it character for character.
  Every command, flag, file name, number and name in the correct option must appear in the excerpt.
- Never ask about things the section does not state. Never invent flags, ids, exit codes or behaviour.
- Avoid facts that change between releases: counts ("seven checks"), version numbers and dates, unless the
  question is about that very fact.
- A wrong option must be wrong everywhere in these docs, not just in this section (for example, do not offer
  `help` as a wrong answer if `help` also lists the commands).
- 1–3 lowercase topics, like "env", "secrets", "ci".
- Put commands, flags, file names and code in `backticks`."""

DOMAIN_RULE = """This is a DOMAIN quiz: every question must be answerable without knowing any particular product.
Do not name a product, brand or tool in the question or the correct answer unless the question is about a standard (Git, Docker, a language) that the topic needs."""

DRAFT_SYSTEM = f"""You write multiple-choice quiz questions from documentation sections, for developers.
{DRAFT_RULES}
{LEVEL_GUIDE}"""

DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "level": {"type": "string", "enum": ["Beginner", "Expert", "Master"]},
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}, "minItems": 4, "maxItems": 4},
                    "correct_index": {"type": "integer", "minimum": 0, "maximum": 3},
                    "explanation": {"type": "string"},
                    "reference": {"type": "string"},
                    "excerpt": {"type": "string"},
                    "topics": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
                },
                "required": ["level", "question", "options", "correct_index", "explanation", "reference", "excerpt", "topics"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["questions"],
    "additionalProperties": False,
}

CHECK_SYSTEM = """You check a quiz question against ONE documentation section.
Use only the section text. Do not use outside knowledge.
Pick the option the section supports. If the section does not support any option, answer -1.
Say whether a careful reader could also defend a different option from this section."""

CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "answer_index": {"type": "integer", "minimum": -1, "maximum": 3},
        "another_defensible": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["answer_index", "another_defensible", "reason"],
    "additionalProperties": False,
}

EVIDENCE_SYSTEM = """You check a quiz question against ONE short quote from documentation.
Use only the quote. Do not use outside knowledge, and do not guess.
answer_index: the option the quote states or directly implies; -1 if the quote does not settle it.
explanation_agrees: whether the given explanation says the same as the option you picked."""

EVIDENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "answer_index": {"type": "integer", "minimum": -1, "maximum": 3},
        "explanation_agrees": {"type": "boolean"},
    },
    "required": ["answer_index", "explanation_agrees"],
    "additionalProperties": False,
}


RIVAL_SYSTEM = f"""You check the WRONG options of a quiz question against several documentation sections.
Use only the sections. For each wrong option, decide whether these sections make it a correct answer
to the question too (for example another command that also does it). List those options; list none
if every wrong option is clearly wrong here. Also say which level the question fits.
{LEVEL_GUIDE}"""

RIVAL_SCHEMA = {
    "type": "object",
    "properties": {
        "also_correct": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 3}, "maxItems": 3},
        "level": {"type": "string", "enum": ["Beginner", "Expert", "Master"]},
    },
    "required": ["also_correct", "level"],
    "additionalProperties": False,
}


def rival_user(sections: list[tuple[str, str]], question: str, correct: str, wrong: list[tuple[int, str]]) -> str:
    parts = ["Sections:"] + [f"=== {url}\n{text}" for url, text in sections]
    parts.append(f"Question: {question}\nCorrect option: {correct}\nWrong options:\n" + "\n".join(f"{i}. {o}" for i, o in wrong))
    return "\n\n".join(parts)


def plan_user(pages: list[tuple[str, str, str]], targets: dict[str, int], kind: str, subject: str) -> str:
    lines = ["Pages (id | title | headings):"]
    lines += [f"{pid} | {title} | {heads}" for pid, title, heads in pages]
    # The instruction comes last: the long, shared part first lets the model server reuse its work.
    lines += ["", f"Subject: {subject} ({kind} quiz).", "Questions needed: " + ", ".join(f"{k} {v}" for k, v in targets.items()) + "."]
    return "\n".join(lines)


def draft_user(topic: str, level: str, count: int, sections: list[tuple[str, str]], kind: str, avoid: list[str]) -> str:
    parts = ["Sections:"]
    for url, text in sections:
        parts.append(f"=== {url}\n{text}")
    if avoid:
        # All of them, trimmed: a partial list is what let near-duplicates through.
        parts.append("Do not repeat or rephrase these existing questions:\n" + "\n".join(f"- {q[:140]}" for q in avoid[:200]))
    if kind == "domain":
        parts.append(DOMAIN_RULE)
    parts.append(f"Write {count} {level} question(s) about: {topic}.")
    return "\n\n".join(parts)


def check_user(section_text: str, question: str, options: list[str]) -> str:
    opts = "\n".join(f"{i}. {o}" for i, o in enumerate(options))
    return f"Section:\n{section_text}\n\nQuestion: {question}\nOptions:\n{opts}"


def evidence_user(excerpt: str, question: str, options: list[str], explanation: str) -> str:
    opts = "\n".join(f"{i}. {o}" for i, o in enumerate(options))
    return f"Quote:\n{excerpt}\n\nQuestion: {question}\nOptions:\n{opts}\n\nExplanation: {explanation}"
