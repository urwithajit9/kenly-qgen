# kenly-qgen

Draft quiz questions for [Kenly](https://kenly.dev) from a documentation site. Give it a docs address, get back a Markdown file of verified draft questions in Kenly's upload format, ready for a person to review.

**Nothing it writes is published automatically.** Every question still needs a person to check it against its reference and approve it.

This is plan 7 ("Questions generated from a docs site") in the Kenly repo.

## What it does

```
docs URL → 1 Collect → 2 Plan topics → 3 Draft → 4 Verify → draft .md (+ rejected.json)
```

1. **Collect.** Finds pages through `llms.txt`, then `sitemap.xml`, then a same-site crawl. It splits each page into sections at its headings and keeps the anchors, so every question can deep-link. While collecting, it:
   - follows `robots.txt`;
   - waits at least 1 second between requests;
   - stops at 500 pages;
   - identifies itself as `KenlyBot`;
   - refuses to fetch private or internal addresses.
2. **Plan.** The model sees each section's title and its first lines, then spreads the questions over topics and levels: Beginner 15, Expert 24 and Master 30 by default. Those are the pool sizes Kenly needs to serve 5, 8 and 10 questions per attempt.
3. **Draft.** For each topic, the model gets only the relevant sections and returns structured JSON. Each question has four options, one correct answer, an explanation in its own words, the URL of the supporting section, and a short exact excerpt.
4. **Verify.** A draft is dropped if any of these checks fails:

   | Check | Rule |
   |---|---|
   | Format | Four distinct options; sensible lengths; no "all/none of the above"; the correct option isn't much longer than the others |
   | Reference | The URL is one of the collected sections, its page answered 200, and the anchor exists |
   | Excerpt | The excerpt appears word for word in that section (ignoring spacing and backticks) |
   | Duplicate | Not too similar to an existing question (`--existing`) or to another draft |
   | Neutral | Domain quizzes only: the question and its answer don't name a product from `--products` |
   | Second answer | A separate call sees only the cited section and the shuffled options. It must pick the same option and must not find another one defensible |

5. **Output.** The output is Kenly Markdown that Kenly's validator accepts. Each question carries:
   - a `> Reference:` line with the section hash and read date;
   - the excerpt in an HTML comment, for the reviewer.

   Both are ignored on upload. Rejected drafts and the reasons they failed go to `*.rejected.json`.

## Run it

You need an OpenAI-compatible model endpoint. The intended one is this repo's Modal deployment ([docs/MODAL.md](docs/MODAL.md)). A local vLLM or Ollama server, or a hosted provider, works too.

Settings live in a git-ignored `.env`, managed with [evnx](https://evnx.dev): `evnx validate` checks it against `.evnx.toml`, `scripts/modal-secret.sh` pushes the tokens to Modal, and `evnx run` passes them to a command without exporting them into your shell (see [docs/MODAL.md](docs/MODAL.md#2-secrets-kept-in-env-with-evnx)):

```bash
pip install -e ".[dev]"
evnx run -- kenly-qgen generate --url https://docs.evnx.dev --kind tool --subject "the evnx CLI" \
  --prefix evnx --existing ../kenly-platform/content/kenly-quizzes/evnx.md \
  --out out/evnx.draft.md -v
```

For a **domain** quiz, add `--kind domain` and list the product names a question must not depend on:

```bash
kenly-qgen generate --url https://12factor.net --kind domain --subject "environment files and secrets" \
  --products evnx,dotenvx,doppler --prefix env --out out/env.draft.md
```

Then review the draft. Delete or fix questions, keeping each one true to its reference. Validate it with Kenly's checker and add it as you would hand-written questions:

```bash
cd ../kenly-platform && pnpm tsx scripts/validate-questions.ts ../kenly-qgen/out/evnx.draft.md
```

## Web page and job API (on Modal)

`modal deploy modal_app.py` also deploys a small API with a web page at its root:
`https://<workspace>--kenly-qgen-api.modal.run/`. Paste the API token, fill in the docs URL and counts,
start a job, and download the draft `.md` when it is done. The page holds no secret; the token stays in
that browser tab. Kenly's admin will call the same API in plan 7 phase B.

```bash
curl -X POST https://<you>--kenly-qgen-api.modal.run/jobs \
  -H "authorization: Bearer $KENLY_QGEN_API_TOKEN" -H "content-type: application/json" \
  -d '{"url": "https://docs.evnx.dev", "kind": "tool", "prefix": "evnx"}'
# {"id": "fc-…"}
curl -H "authorization: Bearer $KENLY_QGEN_API_TOKEN" https://<you>--kenly-qgen-api.modal.run/jobs/fc-…
# {"status": "running"} … then {"status": "done", "markdown": "…", "report": {…}, "rejected": "…"}
```

## Develop

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]" && .venv/bin/pytest -q
```

The tests use a mock docs site and a fake model, so they need no network and no GPU.

## Layout

| File | What |
|---|---|
| `src/kenly_qgen/collect.py` | Discovery, robots.txt, rate limit, SSRF guard, HTML/Markdown → sections |
| `src/kenly_qgen/generate.py` | Coverage plan (repaired and scaled to targets) and drafting |
| `src/kenly_qgen/verify.py` | The automatic checks |
| `src/kenly_qgen/output.py` | Kenly Markdown, report, rejected list, reading existing questions |
| `src/kenly_qgen/prompts.py` | Prompts and JSON schemas (the style guide) |
| `src/kenly_qgen/llm.py` | OpenAI-compatible client with retries; tolerant JSON parsing |
| `modal_app.py` | vLLM model server + job API on Modal |
| `docs/DESIGN.md` | Decisions and what's next |
