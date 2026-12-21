"""kenly-qgen generate --url https://docs.example.com --kind tool --out drafts.md

The model endpoint comes from flags or the environment:
  KENLY_QGEN_LLM_URL    OpenAI-compatible base URL (the Modal vLLM endpoint, or any provider)
  KENLY_QGEN_LLM_MODEL  model name the endpoint expects
  KENLY_QGEN_LLM_KEY    bearer token (the Modal endpoint's API key)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from .llm import OpenAICompatible
from .output import rejected_json
from .pipeline import DEFAULT_TARGETS, Job, run


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kenly-qgen", description="Draft Kenly quiz questions from a docs site.")
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="collect, draft and verify; write a draft Markdown file for review")
    g.add_argument("--url", required=True, help="docs root, e.g. https://docs.evnx.dev")
    g.add_argument("--kind", choices=["tool", "domain"], default="tool")
    g.add_argument("--subject", default="", help='what the quiz is about, e.g. "the evnx CLI"')
    g.add_argument("--prefix", default="gen", help="question id prefix, e.g. evnx")
    g.add_argument("--counts", default="15,24,30", help="Beginner,Expert,Master pool sizes")
    g.add_argument("--products", default="", help="comma-separated names a domain question must not need")
    g.add_argument("--existing", type=Path, help="existing Kenly Markdown file, to avoid duplicates")
    g.add_argument("--out", type=Path, required=True)
    g.add_argument("--max-pages", type=int, default=500)
    g.add_argument("--delay", type=float, default=1.0, help="seconds between requests (be polite)")
    g.add_argument("--llm-url", default=os.environ.get("KENLY_QGEN_LLM_URL", ""))
    g.add_argument("--model", default=os.environ.get("KENLY_QGEN_LLM_MODEL", "Qwen/Qwen3-14B"))
    g.add_argument("--api-key", default=os.environ.get("KENLY_QGEN_LLM_KEY", ""))
    g.add_argument("--fresh", action="store_true", help="ignore the saved copy of the site")
    g.add_argument("--cache-dir", type=Path, default=Path(os.environ.get("KENLY_QGEN_CACHE", ".kenly-qgen-cache")), help="where the 24 h site copy is kept")
    g.add_argument("-v", "--verbose", action="store_true")
    e = sub.add_parser("eval", help="score the checks against labelled drafts (see evals/)")
    e.add_argument("labels", type=Path)
    e.add_argument("--site", default="", help="docs root; with --llm-url, runs every check (otherwise only the cheap ones, offline)")
    e.add_argument("--llm-url", default=os.environ.get("KENLY_QGEN_LLM_URL", ""))
    e.add_argument("--model", default=os.environ.get("KENLY_QGEN_LLM_MODEL", "Qwen/Qwen3-14B"))
    e.add_argument("--api-key", default=os.environ.get("KENLY_QGEN_LLM_KEY", ""))
    e.add_argument("--rows", action="store_true", help="print every draft's verdict")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING, format="%(levelname)s %(message)s") if a.cmd == "generate" else None
    if a.cmd == "eval":
        from .evaluate import run_eval

        llm = None
        if a.site and a.llm_url:
            extra = {"chat_template_kwargs": {"enable_thinking": False}} if "qwen3" in a.model.lower() else None
            llm = OpenAICompatible(a.llm_url, a.model, a.api_key, extra=extra)
        res = run_eval(a.labels, llm=llm, site=a.site or None)
        if not a.rows:
            res.pop("rows")
        print(json.dumps(res, indent=2))
        return 0
    if not a.llm_url:
        p.error("set --llm-url or KENLY_QGEN_LLM_URL (see README: deploy modal_app.py first)")
    counts = [int(x) for x in a.counts.split(",")]
    if len(counts) != 3 or any(c < 0 for c in counts):
        p.error("--counts takes three numbers, like 15,24,30")
    job = Job(
        url=a.url,
        kind=a.kind,
        subject=a.subject,
        prefix=a.prefix,
        targets=dict(zip(DEFAULT_TARGETS, counts)),
        products=[x.strip() for x in a.products.split(",") if x.strip()],
        existing_markdown=a.existing.read_text() if a.existing else "",
        max_pages=a.max_pages,
        delay=a.delay,
    )
    extra = {"chat_template_kwargs": {"enable_thinking": False}} if "qwen3" in a.model.lower() else None
    from .collect import CrawlCache

    job.fresh = a.fresh
    res = run(job, OpenAICompatible(a.llm_url, a.model, a.api_key, extra=extra), cache=CrawlCache(a.cache_dir))
    a.out.write_text(res.markdown)
    a.out.with_suffix(".rejected.json").write_text(rejected_json(res.verified))
    print(json.dumps(res.report, indent=2))
    print(f"\nWrote {a.out} (review it, then validate with: pnpm tsx scripts/validate-questions.ts {a.out})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
