# Design notes and decisions

Plan 7 in kenly-platform (`docs/plan/Kenly 7 — Questions generated from a docs site.md`) describes the pipeline. This file records what was decided while building it. These decisions were made without the owner present (Dec 20, 2026), so each one is open to change.

| Decision | Chosen | Why | Alternative |
|---|---|---|---|
| Where it lives | A **separate repo** (`kenly-qgen`, Python) | The owner asked for a new project. Python has the best crawling and LLM tooling, and Modal is Python-first. Kenly's TypeScript stays free of GPU and ML dependencies | A `pnpm gen:questions` script inside kenly-platform |
| Hosting | **Modal**, with vLLM serving an open model | The owner's choice. It scales to zero, so nothing costs money while idle | A hosted API (Claude, OpenAI). The client is OpenAI-compatible, so you can switch with `--llm-url` |
| Model | **Qwen3-14B** on one L40S, thinking off | Strong at JSON output; Apache-2.0; fits one GPU | Qwen3-8B (cheaper) or Qwen3-32B-AWQ (better). See MODAL.md |
| Drafting and checking model | **The same model**, with a fresh context and shuffled options for the check | One GPU, so one container to keep warm. The check sees only the cited section, so it can't simply repeat the draft | A second, different model for checks, which would be more independent. Worth trying once the first evnx run is measured |
| Output | **Kenly Markdown** plus `rejected.json` | Uses the existing review flow (PR on `content/`, or the admin upload) and the existing validator | Writing drafts straight into the admin (phase B) |
| Excerpt | Kept only as an HTML comment in the draft | Plan 7: used to verify the question, never published | — |
| Job API | `POST /jobs` and `GET /jobs/{id}`, bearer token | What Kenly's admin needs in phase B. Async because a run takes minutes | A webhook back to Kenly when a job is done (add with phase B) |
| Politeness | robots.txt, 1 request a second, 500 pages, `KenlyBot` user agent | Plan 7 §1 | — |
| SSRF | Private and internal addresses refused for every request and redirect | The job API fetches URLs it is given | DNS-pinning transport (stricter, more code) |

## Next steps

1. **First real run on evnx** (plan 7 §7). Compare the output with the 69 hand-written evnx questions. Measure:
   - the pass rate;
   - how many you'd approve unchanged;
   - the GPU minutes used.
2. **Phase B in Kenly:**
   - a **Questions → Generate from docs** button in the admin, which calls the job API and stores drafts with `review_status = draft`;
   - an email to the owner when the drafts are ready;
   - generation limited to the workspace's own allowed domains.
3. **Freshness (phase C):** store each question's section hash. A weekly re-collect marks questions whose section changed as "source changed, check".
4. **Live link check:** re-check reference URLs just before review, in case the docs changed since collection.
