"""Data passed between the pipeline steps."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Level = Literal["Beginner", "Expert", "Master"]
LEVELS: tuple[Level, ...] = ("Beginner", "Expert", "Master")
TOPIC_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def normalise(text: str) -> str:
    """Lowercase, collapse whitespace, drop markdown backticks and curly quotes: for comparisons only."""
    t = text.replace("`", "").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", t).strip().lower()


def text_hash(text: str) -> str:
    return hashlib.sha256(normalise(text).encode()).hexdigest()[:16]


class Section(BaseModel):
    """One headed section of a docs page, as read on a given date."""

    id: str  # s1, s2… stable within a run; what the LLM refers to
    page_url: str
    anchor: str | None  # the heading's id, when the page has one
    title: str
    text: str
    hash: str
    read_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))

    @property
    def url(self) -> str:
        return f"{self.page_url}#{self.anchor}" if self.anchor else self.page_url


class PlanItem(BaseModel):
    level: Level
    topic: str
    section_ids: list[str]
    count: int = Field(ge=1, le=12)


class Plan(BaseModel):
    items: list[PlanItem]


class Draft(BaseModel):
    """A question as the drafting model returns it."""

    level: Level
    question: str
    options: list[str] = Field(min_length=4, max_length=4)
    correct_index: int = Field(ge=0, le=3)
    explanation: str
    reference: str  # must be the URL of one of the given sections
    excerpt: str  # short exact quote from that section; never published
    topics: list[str] = Field(default_factory=list)

    @field_validator("topics")
    @classmethod
    def _topics(cls, v: list[str]) -> list[str]:
        out = []
        for t in v:
            t = re.sub(r"[^a-z0-9-]+", "-", t.strip().lower()).strip("-")[:32]
            if t and TOPIC_RE.match(t) and t not in out:
                out.append(t)
        return out[:4]


class Check(BaseModel):
    name: str
    ok: bool
    detail: str = ""


class Verified(BaseModel):
    draft: Draft
    section: Section | None
    checks: list[Check]

    @property
    def passed(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]
