"""Fixes from the evnx.dev runs: a landing page whose headings have no ids, a root that redirects to www,
and top-up rounds that ballooned when nothing passed."""
import json

import httpx

from kenly_qgen.collect import Collector, html_sections
from kenly_qgen.models import PlanItem
from kenly_qgen.pipeline import Job, run, top_up_items
from kenly_qgen.prompts import DRAFT_SYSTEM

from test_pipeline import FakeLLM, good_draft, site
import test_pipeline

LANDING = """<html><head><title>evnx</title></head><body><main>
<h2>Validate before you ship</h2><p>evnx validate compares your .env with the template and reports missing names.</p>
<h2>Find leaked secrets</h2><p>evnx scan looks for values that look like real keys, such as AWS access keys.</p>
<h2 id="install">Install</h2><p>Install evnx with the script, with npm, or with winget on Windows machines.</p>
</main></body></html>"""


def test_sections_without_heading_ids_get_distinct_links():
    secs, _ = html_sections("https://www.evnx.dev/", LANDING)
    urls = [s.url for s in secs]
    assert len(set(urls)) == len(urls) == 3
    assert urls[0] == "https://www.evnx.dev/#:~:text=Validate%20before%20you%20ship"
    assert urls[2] == "https://www.evnx.dev/#install"  # real ids are kept


def test_a_single_section_without_an_id_keeps_the_plain_page_link():
    secs, _ = html_sections("https://x.dev/a", "<main><h2>Only</h2><p>" + "words " * 20 + "</p></main>")
    assert [s.url for s in secs] == ["https://x.dev/a"]


def test_the_root_redirect_to_www_is_followed_so_its_links_count_as_the_same_site():
    pages = {
        "/": '<main><h2>Home</h2><p>Welcome to the docs home page with enough words to count as a section.</p><a href="https://www.evnx.dev/guide">Guide</a></main>',
        "/guide": "<main><h2>Guide</h2><p>The guide explains how validation works across every environment file.</p></main>",
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "evnx.dev":
            return httpx.Response(301, headers={"location": f"https://www.evnx.dev{req.url.path}"})
        body = pages.get(req.url.path)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    res = Collector("https://evnx.dev", client=client, delay=0, sleep=lambda s: None).collect()
    assert sorted(res.pages) == ["https://www.evnx.dev/", "https://www.evnx.dev/guide"]


def test_top_up_asks_for_the_shortfall_not_six_per_topic():
    items = [PlanItem(level="Beginner", topic=f"t{i}", section_ids=["s1"], count=3) for i in range(7)]
    items += [PlanItem(level="Expert", topic="e", section_ids=["s1"], count=4)]
    out = top_up_items(items, {"Beginner": 3})
    assert sum(i.count for i in out) == 3 and {i.level for i in out} == {"Beginner"}


def test_a_round_that_keeps_nothing_stops_the_top_ups(monkeypatch):
    bad = good_draft(excerpt="These words are nowhere on the page at all, not even close to anything it says.")
    test_pipeline.ALL = [bad]

    class Counting(FakeLLM):
        def complete(self, system, user, *, schema=None, temperature=0.2):
            if system == DRAFT_SYSTEM:
                self.calls["draft"] += 1
                return json.dumps({"questions": [bad]})
            return super().complete(system, user, schema=schema, temperature=temperature)

    llm = Counting([bad])
    res = run(Job(url="https://docs.example.dev", targets={"Beginner": 2, "Expert": 0, "Master": 0}, delay=0), llm, client=site())
    assert res.report["passed"] == 0
    assert "draft_1_s" not in res.report["timings"]  # no top-up round
    assert "kept nothing" in res.report["stopped"]
    assert res.report["finished_at"].endswith("+00:00") and res.report["timings"]["total_s"] >= 0


def test_small_sites_get_a_warning():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/":
            return httpx.Response(200, text=LANDING, headers={"content-type": "text/html"})
        return httpx.Response(404)

    d = good_draft(reference="https://evnx.dev/#:~:text=Validate%20before%20you%20ship",
                   excerpt="evnx validate compares your .env with the template and reports missing names")
    test_pipeline.ALL = [d]
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    res = run(Job(url="https://evnx.dev", targets={"Beginner": 1, "Expert": 0, "Master": 0}, delay=0), FakeLLM([d]), client=client)
    assert res.report["pages"] == 1
    assert "docs address" in res.report["warnings"][0]
    assert res.report["failures_by_check"].get("excerpt", 0) == 0  # the landing-page section is found now
