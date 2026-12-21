# Accuracy and speed

How kenly-qgen decides that a draft is worth a person's review, how that is measured, and what makes a run fast.

## The checks

Cheap checks run on every draft, in order:

| Check | Rejects |
|---|---|
| format | wrong lengths, repeated options, "all of the above", a correct option much longer than the rest |
| reference | a link that isn't one of the collected sections, a page that didn't answer 200, a missing anchor |
| excerpt | a quote that isn't in the cited section word for word (near-misses of 90% or more are repaired first) |
| literal | a command, `--flag`, file name, id or number in the correct option that the quote doesn't contain. Docs that render `--` as an em dash are handled |
| stable | an answer that depends on a count ("seven checks"), a version or a year, unless the question asks for it |
| neutral | (topic quizzes) a product name in the question or answer |
| duplicate | a near-copy of an existing question, or of one already kept |

Model checks run only for drafts that passed the cheap ones, several at a time:

| Check | How |
|---|---|
| second_answer | the model answers again from the **whole section**, options shuffled; it must pick the marked option and see no other defensible one |
| evidence | the model answers from the **quote alone**, twice with different orders; both times it must pick the marked option, and the explanation must agree with it |
| rivals | the 4 sections most related to the question and its wrong options (word overlap, no model) are shown with the wrong options; none may be correct there too (`evnx help` also lists commands). The same call rates the level; a draft two levels off (Beginner read as Master) is dropped |

## Measuring

`evals/` holds drafts a person labelled **good**, **fix** or **wrong**, with the reason. Run the checks against them before and after any change to the prompts or checks:

```bash
kenly-qgen eval evals/evnx-docs-2026-12-20.jsonl --rows                       # cheap checks, offline
evnx run -- kenly-qgen eval evals/evnx-docs-2026-12-20.jsonl \
  --site https://docs.evnx.dev --llm-url "$SERVE_URL" --api-key "$KENLY_QGEN_LLM_KEY"   # every check
```

The output reports:
- **precision_pct:** passed drafts that are good;
- **good_kept_pct:** good drafts that pass;
- **wrong_caught_pct** and **fix_caught_pct**.

Raise precision without letting good_kept drop. Add every reviewed run to `evals/`.

**Baseline** (the first real run, 23 drafts reviewed by hand): 13 good, 5 fix, 5 wrong delivered (57% good). The cheap checks alone now catch 2 of the 5 wrong and 2 of the 5 fix, keeping 12 of the 13 good ones. The `evidence` check targets the remaining wrong ones (quote real, answer not supported).

## Speed

| What | Effect |
|---|---|
| Model calls side by side (`KENLY_QGEN_CONCURRENCY`, default 8) | vLLM batches them; the logs showed one request at a time and ~20 tokens/s before |
| GPU start-up during the crawl | the cold start (minutes) overlaps reading the site (minutes) |
| Plan over pages with their headings | every page is seen (the old plan saw only the first 400 sections) in far fewer tokens |
| Shared text first in every prompt | vLLM's prefix cache can reuse it across calls |
| 24 h site copy (`kenly-qgen-crawl` volume) | a repeat run asks each page "changed?" (304 Not Modified, 4 a second) instead of downloading it at 1 a second; **Fetch a fresh copy** skips it |

## Progress

The pipeline reports five steps: read the docs, start the model, plan topics, write questions, check questions. Each has a state, and counts where there are any. On Modal the snapshot is kept in the `kenly-qgen-progress` Dict, and `GET /jobs/{id}` returns it as `progress` while the job runs.
