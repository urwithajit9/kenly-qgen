import json
import re
import threading

import httpx
import pytest

from kenly_qgen.collect import BlockedHost, Collector, html_sections, markdown_sections, public_only
from kenly_qgen.llm import parse_json
from kenly_qgen.models import Draft, PlanItem, Section, text_hash
from kenly_qgen.output import existing_questions, to_markdown
from kenly_qgen.pipeline import Job, run
from kenly_qgen.prompts import CHECK_SYSTEM, DRAFT_SYSTEM, EVIDENCE_SYSTEM, PLAN_SYSTEM, RIVAL_SYSTEM
from kenly_qgen.generate import rebalance
from kenly_qgen.verify import check_excerpt, check_format, similarity

PAGE_INIT = """<html><head><title>init</title></head><body>
<nav><a href="/cli/sync">Sync</a> Navigation text that must be dropped entirely</nav>
<main><h1 id="init">evnx init</h1><p>Creates a new project.</p>
<h2 id="files">Files it writes</h2><p>The init command writes a .env.example, a .env and the .evnx.toml contract in the current directory.</p>
<pre><code>evnx init --yes</code></pre><button>Copy</button>
<h2>No id here</h2><p>This section has a heading without an id so links cannot point at it directly at all.</p>
</main><footer>Footer text</footer></body></html>"""
PAGE_SYNC = """<html><body><main><h2 id="direction">Direction</h2>
<p>Use sync with the reverse direction to copy values from .env back into .env.example as placeholders.</p></main></body></html>"""
LLMS = "# evnx\n- [Init](https://docs.example.dev/cli/init)\n- [Sync](https://docs.example.dev/cli/sync)\n- [Secret](https://docs.example.dev/cli/secret)\n"


def site(log: list[str] | None = None) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        if log is not None:
            log.append(str(req.url))
        p = req.url.path
        if p == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /cli/secret\n")
        if p == "/llms.txt":
            return httpx.Response(200, text=LLMS, headers={"content-type": "text/plain"})
        if p == "/cli/init":
            return httpx.Response(200, text=PAGE_INIT, headers={"content-type": "text/html"})
        if p == "/cli/sync":
            return httpx.Response(200, text=PAGE_SYNC, headers={"content-type": "text/html"})
        return httpx.Response(404, text="no")

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://docs.example.dev")


def test_collect_uses_llms_txt_respects_robots_and_strips_chrome():
    calls: list[str] = []
    res = Collector("https://docs.example.dev", client=site(calls), delay=0).collect()
    assert res.source == "llms.txt"
    assert "https://docs.example.dev/cli/secret" in res.skipped
    assert not any(u.endswith("/cli/secret") for u in calls)
    urls = [s.url for s in res.sections]
    assert "https://docs.example.dev/cli/init#files" in urls
    assert "https://docs.example.dev/cli/sync#direction" in urls
    files = next(s for s in res.sections if s.anchor == "files")
    assert "```\nevnx init --yes\n```" in files.text
    assert "Navigation" not in " ".join(s.text for s in res.sections)
    assert "Copy" not in files.text
    no_id = next(s for s in res.sections if s.title == "No id here")
    assert no_id.anchor is None and no_id.url == "https://docs.example.dev/cli/init"
    assert [s.id for s in res.sections] == [f"s{i+1}" for i in range(len(res.sections))]


def test_collect_waits_between_requests():
    waits: list[float] = []
    Collector("https://docs.example.dev", client=site(), delay=1.0, sleep=waits.append).collect()
    assert waits and all(0 < w <= 1.0 for w in waits)


def test_ssrf_guard_blocks_private_addresses():
    with pytest.raises(BlockedHost):
        public_only(httpx.Request("GET", "http://127.0.0.1/"))
    with pytest.raises(BlockedHost):
        public_only(httpx.Request("GET", "http://169.254.169.254/latest/meta-data"))


def test_markdown_sections_use_github_anchors_and_ignore_fenced_hashes():
    md = "# Title\nIntro paragraph that is long enough to keep as a section.\n## Sync direction\n```\n# not a heading\n```\nReverse copies values back into the example file as placeholders."
    secs = markdown_sections("https://x.dev/a.md", md)
    assert [s.anchor for s in secs] == ["title", "sync-direction"]
    assert "# not a heading" in secs[1].text


def test_parse_json_tolerates_fences_and_think_blocks():
    assert parse_json('<think>hmm</think>```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('Here you go: {"a": [1, 2]} thanks') == {"a": [1, 2]}


def test_rebalance_hits_targets_and_splits_big_items():
    secs = [Section(id=f"s{i}", page_url="u", anchor=None, title="t", text="x" * 50, hash="h") for i in range(9)]
    items = [PlanItem(level="Beginner", topic="a", section_ids=["s1"], count=2), PlanItem(level="Beginner", topic="b", section_ids=["s2"], count=1)]
    out = rebalance(items, {"Beginner": 15, "Expert": 4, "Master": 0}, secs)
    assert sum(i.count for i in out if i.level == "Beginner") == 15
    assert sum(i.count for i in out if i.level == "Expert") == 4  # planned by the fallback
    assert all(i.count <= 6 for i in out)
    assert not any(i.level == "Master" for i in out)


def good_draft(**kw) -> dict:
    d = {
        "level": "Beginner",
        "question": "Which files does `evnx init` create in a new project?",
        "options": ["Only `.env`", "A `.env.example`, a `.env` and the `.evnx.toml` contract", "`.env.production` only", "`evnx.json` and `.env.local`"],
        "correct_index": 1,
        "explanation": "The init command writes the example file, the real file and the contract, so a project starts with all three.",
        "reference": "https://docs.example.dev/cli/init#files",
        "excerpt": "The init command writes a .env.example, a .env and the .evnx.toml contract",
        "topics": ["evnx", "Init"],
    }
    d.update(kw)
    return d


class FakeLLM:
    """Plans one item per level, drafts what the test gives it, and answers checks by matching the excerpt."""

    def __init__(self, drafts: list[dict], wrong_check_for: set[str] = frozenset()):
        self.drafts = drafts
        self.wrong = wrong_check_for
        self.calls = {"plan": 0, "draft": 0, "check": 0, "evidence": 0, "warm": 0, "rivals": 0}
        self.lock = threading.Lock()

    def complete(self, system, user, *, schema=None, temperature=0.2):
        with self.lock:
            return self._complete(system, user)

    def _complete(self, system, user):
        if system.startswith("Reply with the word ok"):
            self.calls["warm"] += 1
            return "ok"
        if system == PLAN_SYSTEM:
            self.calls["plan"] += 1
            ids = re.findall(r"^(p\d+) \|", user, flags=re.M)
            return json.dumps({"items": [{"level": "Beginner", "topic": "init", "page_ids": ids[:2], "count": 2}, {"level": "Expert", "topic": "sync", "page_ids": ["nope", ids[-1]], "count": 1}]})
        if system == DRAFT_SYSTEM:
            self.calls["draft"] += 1
            batch, self.drafts = self.drafts, []
            return json.dumps({"questions": batch})
        if system == CHECK_SYSTEM:
            self.calls["check"] += 1
            q = re.search(r"Question: (.*)", user).group(1)
            opts = re.findall(r"^(\d)\. (.*)$", user, flags=re.M)
            target = next(d for d in ALL if d["question"] == q)
            correct = target["options"][target["correct_index"]]
            idx = next(int(i) for i, o in opts if o == correct)
            if q in self.wrong:
                idx = (idx + 1) % 4
            return json.dumps({"answer_index": idx, "another_defensible": False, "reason": "matches"})
        if system == EVIDENCE_SYSTEM:
            self.calls["evidence"] += 1
            q = re.search(r"Question: (.*)", user).group(1)
            opts = re.findall(r"^(\d)\. (.*)$", user, flags=re.M)
            target = next(d for d in ALL if d["question"] == q)
            correct = target["options"][target["correct_index"]]
            return json.dumps({"answer_index": next(int(i) for i, o in opts if o == correct), "explanation_agrees": True})
        if system == RIVAL_SYSTEM:
            self.calls["rivals"] += 1
            return json.dumps({"also_correct": [], "level": "Expert"})
        raise AssertionError(system[:40])


ALL: list[dict] = []


def test_pipeline_keeps_only_verified_questions_and_writes_kenly_markdown():
    global ALL
    ok = good_draft()
    bad_excerpt = good_draft(question="What does `evnx init` print when it finishes successfully?", excerpt="It prints a friendly banner with confetti")
    bad_ref = good_draft(question="Where does evnx store its encrypted vault keys on disk?", reference="https://docs.example.dev/cli/vault#keys")
    dup = good_draft(question="Which files does `evnx init` create for a new project?")
    disagree = good_draft(
        question="What does sync with the reverse direction do?",
        options=["Copies values from `.env` back into `.env.example` as placeholders", "Deletes keys from `.env` that are missing in `.env.example`", "Pushes every secret in `.env` to the configured cloud vault", "Encrypts `.env.example` with the project key before committing"],
        correct_index=0,
        reference="https://docs.example.dev/cli/sync#direction",
        excerpt="Use sync with the reverse direction to copy values from .env back into .env.example as placeholders",
        explanation="Reverse sync fills the example file from the real one, writing placeholders instead of secret values.",
        topics=["sync"],
    )
    ALL = [ok, bad_excerpt, bad_ref, dup, disagree]
    llm = FakeLLM([ok, bad_excerpt, bad_ref, dup, disagree], wrong_check_for={disagree["question"]})
    res = run(Job(url="https://docs.example.dev", prefix="evnx", targets={"Beginner": 2, "Expert": 1, "Master": 0}, delay=0), llm, client=site())

    passed = [v.draft.question for v in res.verified if v.passed]
    assert passed == [ok["question"]]
    why = {v.draft.question: {c.name for c in v.failures} for v in res.verified}
    assert why[bad_excerpt["question"]] == {"excerpt", "literal"}  # its quote names none of the files in the answer
    assert "reference" in why[bad_ref["question"]]
    assert why[dup["question"]] == {"duplicate"}
    assert why[disagree["question"]] == {"second_answer"}
    assert llm.calls["check"] == 2  # only drafts that passed the cheap checks reach the second answer
    assert llm.calls["evidence"] == 2  # and only one that passed it is read again from the excerpt, twice
    assert llm.calls["warm"] == 1
    assert llm.calls["rivals"] == 1  # and then its wrong options are checked across the docs
    assert res.report["passed"] == 1 and res.report["short_of_target"] == {"Beginner": 1, "Expert": 1, "Master": 0}

    md = res.markdown
    assert "NOT REVIEWED" in md
    blocks = re.split(r"^##\s+", md, flags=re.M)[1:]
    assert len(blocks) == 1
    lines = blocks[0].splitlines()
    assert lines[0] == "[Beginner] evnx-b01"
    assert sum(1 for l in lines if re.match(r"^- \[x\] ", l)) == 1
    assert sum(1 for l in lines if re.match(r"^- \[[ x]\] ", l)) == 4
    assert "> Topics: evnx, init" in lines
    assert "> Hook: Read more at https://docs.example.dev/cli/init#files" in lines
    assert any(l.startswith("<!-- excerpt:") for l in lines)


def test_domain_quizzes_refuse_product_names():
    from kenly_qgen.verify import check_neutral

    d = Draft.model_validate(good_draft())
    assert not check_neutral(d, ["evnx"]).ok
    assert check_neutral(d, ["dotenvx"]).ok


def test_format_checks():
    d = Draft.model_validate(good_draft(options=["All of the above", "b", "c", "d"], correct_index=1))
    assert not check_format(d).ok
    long = Draft.model_validate(good_draft(options=["a", "This is the correct and very much longer option by far, giving it away", "b", "c"], correct_index=1))
    assert "longer" in check_format(long).detail


def test_excerpt_check_is_whitespace_and_backtick_insensitive():
    s = Section(id="s1", page_url="u", anchor="a", title="t", text="Run `evnx  init`\nto write the contract file in the project.", hash=text_hash("x"))
    assert check_excerpt(Draft.model_validate(good_draft(excerpt="Run evnx init to write the contract file")), s).ok


def test_existing_questions_are_read_for_dedupe():
    md = "## [Beginner] a-1\nWhat is `evnx`?\n- [x] A CLI\n- [ ] A lib\n> Topics: evnx\n"
    assert existing_questions(md) == ["what is evnx?"]
    assert similarity("What is evnx?", "what is evnx") > 0.9


def test_output_respects_counts():
    from kenly_qgen.models import Check, Verified

    v = [Verified(draft=Draft.model_validate(good_draft(question=f"Question number {i} about init files?")), section=None, checks=[Check(name="x", ok=True)]) for i in range(5)]
    md = to_markdown(v, "p", "https://x", "tool", counts={"Beginner": 3})
    assert md.count("## [Beginner]") == 3


def test_llm_client_follows_modal_long_request_redirects():
    from kenly_qgen.llm import OpenAICompatible

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            assert req.headers["authorization"] == "Bearer k"
            return httpx.Response(303, headers={"location": "https://m.example/v1/chat/completions?__modal_function_call_id=fc-1"})
        assert "fc-1" in str(req.url)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    llm = OpenAICompatible("https://m.example", "model", "k", client=client, retries=0)
    assert parse_json(llm.complete("s", "u")) == {"ok": True}


def test_near_miss_excerpts_are_repaired_to_the_source_words_and_far_ones_are_not():
    from kenly_qgen.verify import repair_excerpt

    s = Section(id="s1", page_url="u", anchor="a", title="t",
                text="Intro. The init command writes a .env.example, a .env and the .evnx.toml contract in the current directory. More text follows here.",
                hash="h")
    near = Draft.model_validate(good_draft(excerpt="The init command writes .env.example, a .env and the .evnx.toml contract in the current directory"))
    fixed = repair_excerpt(near, s)
    assert check_excerpt(fixed, s).ok
    assert fixed.excerpt.startswith("The init command writes a .env.example")
    far = Draft.model_validate(good_draft(excerpt="evnx uploads every secret to the cloud vault automatically on each commit"))
    assert repair_excerpt(far, s).excerpt == far.excerpt


def test_top_up_rounds_fill_levels_that_fall_short():
    global ALL
    first = good_draft()
    second = good_draft(question="Which file holds the evnx contract that declares each variable?",
                        options=["`.evnx.toml`", "`.env.lock`", "`evnx.json`", "`.envrc`"], correct_index=0,
                        explanation="The contract lives in .evnx.toml next to the template and the real file.")
    ALL = [first, second]

    class TwoRounds(FakeLLM):
        def complete(self, system, user, *, schema=None, temperature=0.2):
            if system == DRAFT_SYSTEM and self.calls["draft"] == 1:
                self.calls["draft"] += 1
                return json.dumps({"questions": [second]})
            return super().complete(system, user, schema=schema, temperature=temperature)

    llm = TwoRounds([first])
    res = run(Job(url="https://docs.example.dev", targets={"Beginner": 2, "Expert": 0, "Master": 0}, delay=0), llm, client=site())
    assert res.report["passed_by_level"]["Beginner"] == 2
    assert "draft_1_s" in res.report["timings"]
