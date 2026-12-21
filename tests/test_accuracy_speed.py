"""Checks and speed-ups added after the first real runs (docs.evnx.dev, 2026-12-20)."""
import json
import threading
import time

import httpx

from kenly_qgen.collect import Collector, CrawlCache
from kenly_qgen.generate import make_plan, pages_of, pick_sections
from kenly_qgen.models import Draft, Section, text_hash
from kenly_qgen.parallel import pmap
from kenly_qgen.progress import Progress
from kenly_qgen.prompts import EVIDENCE_SYSTEM, PLAN_SYSTEM
from kenly_qgen.verify import check_evidence, check_literal, check_stable, literals


def draft(option: str, excerpt: str, question: str = "Which is right?", explanation: str = "Because the docs say so.") -> Draft:
    return Draft(level="Master", question=question, options=[option, "b", "c", "d"], correct_index=0,
                 explanation=explanation, reference="https://x.dev/a", excerpt=excerpt, topics=["x"])


# ── Cheap checks, on drafts from the real run ────────────────────────────────

def test_literal_rejects_answers_whose_names_and_numbers_are_not_in_the_quote():
    # m03: the blueprint id is not in the quote
    assert not check_literal(draft("evnx init --blueprint t3_modern", "Choose a stack blueprint: > T3 Turbo (Next.js + Clerk + Prisma)")).ok
    # m08: "code 2" is not in the quote
    assert not check_literal(draft("It exits with code 2 and reports that there are no commits yet.", "$ evnx scan —history evnx scan Checking history: HEAD ✓ no commits yet, nothing scanned")).ok


def test_literal_accepts_flags_the_docs_render_with_an_em_dash():
    # docs.evnx.dev turns -- into — even in code; the answer's --flag must still match
    assert check_literal(draft("`evnx scan --staged`", "`evnx scan hook install` writes a `pre-commit` hook that runs `evnx scan —staged`.")).ok
    assert check_literal(draft("`evnx run -- cmd /c <program> <args>`", "Try `evnx run — cmd /c <program> <args>`; this is untested here")).ok
    assert check_literal(draft("evnx --version", "Verify the installation: ```bash evnx —version ```")).ok


def test_literals_finds_code_flags_files_and_numbers():
    assert literals("Run `evnx sync` with --direction reverse on .env.example, exit 14") == ["evnx sync", "--direction", ".env.example", "14"]


def test_stable_rejects_counts_versions_and_years_unless_asked():
    assert not check_stable(draft("It runs seven checks on the project folder.", "doctor runs seven checks")).ok
    assert check_stable(draft("Seven", "doctor runs seven checks", question="How many checks does doctor run?")).ok
    assert not check_stable(draft("Since v0.13.0", "v0.13.0+")).ok
    assert check_stable(draft("It scans the files staged for the next commit", "scan what the next commit records")).ok


# ── Model check: the quote alone must give the marked answer ─────────────────

class QuoteReader:
    """Answers EVIDENCE prompts with a fixed option text, wherever the shuffle put it."""

    def __init__(self, answer: str, agrees: bool = True):
        self.answer, self.agrees, self.calls = answer, agrees, 0

    def complete(self, system, user, *, schema=None, temperature=0.2):
        assert system == EVIDENCE_SYSTEM and user.startswith("Quote:")
        self.calls += 1
        opts = dict((o, int(i)) for i, o in (l.split(". ", 1) for l in user.splitlines() if l[:1].isdigit() and l[1:3] == ". "))
        return json.dumps({"answer_index": opts.get(self.answer, -1), "explanation_agrees": self.agrees})


def test_evidence_check_needs_the_quote_to_give_the_marked_answer_both_times():
    d = draft("It returns an error", "an id that evnx already uses is an error, never an override")
    assert check_evidence(QuoteReader("It returns an error"), d, seed=1).ok
    # m02/m04: the quote supports another option
    assert not check_evidence(QuoteReader("b"), d, seed=1).ok
    # m04: the explanation contradicts the marked option
    assert "explanation" in check_evidence(QuoteReader("It returns an error", agrees=False), d, seed=1).detail
    reader = QuoteReader("It returns an error")
    check_evidence(reader, d, seed=1)
    assert reader.calls == 2


# ── Plan sees every page ──────────────────────────────────────────────────────

def sec(n: int, page: int, title: str, text: str = "Some words about the feature here.") -> Section:
    return Section(id=f"s{n}", page_url=f"https://x.dev/p{page}", anchor=f"a{n}", title=title, text=text, hash=text_hash(text))


def test_plan_lists_every_page_even_on_big_sites_and_picks_matching_sections():
    sections = [sec(i, i // 4, f"Heading {i}") for i in range(1, 1801)]
    sections.append(sec(1801, 999, "Rotating a key", "To rotate a key run evnx set and push the secret again."))
    seen = {}

    class Planner:
        def complete(self, system, user, *, schema=None, temperature=0.2):
            assert system == PLAN_SYSTEM
            seen["user"] = user
            last = user.split("Pages (id | title | headings):")[1].strip().splitlines()
            pid = [l for l in last if "Rotating a key" in l][0].split(" | ")[0]
            return json.dumps({"items": [{"level": "Master", "topic": "rotating a key", "page_ids": [pid], "count": 3}]})

    plan = make_plan(Planner(), sections, {"Beginner": 0, "Expert": 0, "Master": 3}, "tool", "evnx")
    assert "Rotating a key" in seen["user"]  # the old plan showed only the first 400 sections
    assert len(pages_of(sections)) == len({s.page_url for s in sections})
    assert plan.items and plan.items[0].section_ids == ["s1801"]
    assert seen["user"].rstrip().endswith("Master 3.")  # instruction last: the shared listing first


def test_pick_sections_prefers_the_topic_in_titles():
    secs = [sec(1, 1, "Install"), sec(2, 1, "Rotate a key", "rotate the key"), sec(3, 1, "Uninstall")]
    assert pick_sections("rotate key", secs, k=1)[0].id == "s2"


# ── Speed: side by side, in order ─────────────────────────────────────────────

def test_pmap_keeps_order_and_runs_side_by_side():
    active, peak, lock = [0], [0], threading.Lock()

    def slow(x):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.02)
        with lock:
            active[0] -= 1
        return x * 2

    done = []
    assert pmap(slow, range(10), workers=4, on_done=done.append) == [x * 2 for x in range(10)]
    assert peak[0] > 1 and done[-1] == 10


# ── Crawl cache: reuse only what the site says is unchanged ──────────────────

def test_crawl_cache_reuses_unchanged_pages_and_refetches_changed_ones(tmp_path):
    body = {"/a": "<main><h2 id='x'>A</h2><p>" + "alpha " * 20 + "</p></main>", "/b": "<main><h2 id='y'>B</h2><p>" + "beta " * 20 + "</p></main>"}
    etags = {"/a": '"a1"', "/b": '"b1"'}
    full = []

    def handler(req):
        p = req.url.path
        if p == "/sitemap.xml":
            return httpx.Response(200, text="<urlset><url><loc>https://d.dev/a</loc></url><url><loc>https://d.dev/b</loc></url></urlset>")
        if p in body:
            if req.headers.get("if-none-match") == etags[p]:
                return httpx.Response(304)
            full.append(p)
            return httpx.Response(200, text=body[p], headers={"content-type": "text/html", "etag": etags[p]})
        return httpx.Response(404)

    def collect(fresh=False):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return Collector("https://d.dev", client=client, delay=0, cache=CrawlCache(tmp_path), fresh=fresh).collect()

    first = collect()
    assert first.fetched == 2 and first.from_cache == 0
    etags["/b"] = '"b2"'
    body["/b"] = body["/b"].replace("beta", "gamma")
    second = collect()
    assert second.from_cache == 1 and second.fetched == 1
    assert any("gamma" in s.text for s in second.sections) and any("alpha" in s.text for s in second.sections)
    full.clear()
    collect(fresh=True)
    assert sorted(full) == ["/a", "/b"]  # "Fetch a fresh copy" ignores the saved one


def test_crawl_cache_expires(tmp_path):
    now = [1000.0]
    c = CrawlCache(tmp_path, max_age=60, clock=lambda: now[0])
    c.save("https://d.dev/", {"https://d.dev/a": {"text": "x"}})
    assert c.load("https://d.dev/")
    now[0] += 61
    assert c.load("https://d.dev/") == {}


# ── Progress ──────────────────────────────────────────────────────────────────

def test_progress_reports_steps_and_throttles_counts():
    out, now = [], [0.0]
    p = Progress(sink=out.append, min_interval=2.0, clock=lambda: now[0])
    p.step("collect", "active")
    p.step("collect", "active", done=1, total=10)  # within 2 s: held back
    now[0] = 3.0
    p.step("collect", "active", done=5, total=10)
    p.step("collect", "done", done=10, total=10)
    assert len(out) == 3
    first = {s["key"]: s for s in out[-1]["steps"]}
    assert first["collect"] == {"key": "collect", "label": "Read the docs", "state": "done", "done": 10, "total": 10}
    assert [s["key"] for s in out[-1]["steps"]] == ["collect", "model", "plan", "draft", "verify"]


# ── Rivals: wrong options must be wrong across the docs; the level must fit ──

from kenly_qgen.prompts import RIVAL_SYSTEM  # noqa: E402
from kenly_qgen.verify import check_rivals, related_sections  # noqa: E402


class RivalReader:
    def __init__(self, also, level="Beginner"):
        self.also, self.level, self.user = also, level, ""

    def complete(self, system, user, *, schema=None, temperature=0.2):
        assert system == RIVAL_SYSTEM
        self.user = user
        return json.dumps({"also_correct": self.also, "level": self.level})


def test_rivals_reject_a_wrong_option_that_another_page_makes_right():
    # b03: `evnx help` also lists the commands
    d = Draft(level="Beginner", question="Which command lists every evnx subcommand?", options=["evnx list", "evnx commands", "evnx show", "evnx help"],
              correct_index=1, explanation="It prints them.", reference="https://x.dev/install", excerpt="`evnx commands` prints every subcommand", topics=["cli"])
    secs = [sec(1, 1, "Install", "evnx commands prints every subcommand as well."), sec(2, 2, "Help", "evnx help lists all commands with a short description."), sec(3, 3, "Docker", "Containers.")]
    reader = RivalReader([3])
    c = check_rivals(reader, d, secs, secs[0])
    assert not c.ok and "evnx help" in c.detail
    assert "evnx help lists all commands" in reader.user  # the related page was shown, not only the cited one
    assert {"s1", "s2"} <= {s.id for s in related_sections(d, secs, secs[0])}  # the cited section and the related one
    assert check_rivals(RivalReader([]), d, secs, secs[0]).ok
    assert "reads as Master" in check_rivals(RivalReader([], level="Master"), d, secs, secs[0]).detail
    assert check_rivals(RivalReader([], level="Expert"), d, secs, secs[0]).ok  # one level off is a judgement call: kept
