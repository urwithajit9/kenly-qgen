# Deploying on Modal

Modal runs the model on a GPU only while a job is running, and scales to zero afterwards. You pay per second of GPU time, not for an always-on server.

## 1. Account and CLI

```bash
pip install modal
modal setup            # opens the browser to sign in and stores a token in ~/.modal.toml
```

## 2. Secrets, kept in `.env` with evnx

The two tokens live in a git-ignored `.env`, checked by [evnx](https://evnx.dev) against the contract in `.evnx.toml`, and are pushed from there to a Modal secret. `.env` is the single place you change them.

```bash
evnx sync --direction reverse                               # creates .env from .env.example
openssl rand -hex 32 | evnx set KENLY_QGEN_LLM_KEY --yes      # random, never shown or kept in shell history
openssl rand -hex 32 | evnx set KENLY_QGEN_API_TOKEN --yes
evnx validate                                               # both tokens present, 64 hex characters, not placeholders
evnx scan                                                   # nothing secret in files git would commit

scripts/modal-secret.sh                                     # validate, then push only the two tokens to Modal
```

`scripts/modal-secret.sh` runs `evnx validate`, writes the two tokens with `evnx convert --to json` to a private temp file, calls `modal secret create kenly-qgen --from-json … --force` and deletes the file. It doesn't need `python-dotenv` (which `modal secret create --from-dotenv` does), and it keeps the local-only settings (`KENLY_QGEN_LLM_URL`, `KENLY_QGEN_LLM_MODEL`) out of Modal.

To copy a token somewhere, such as the web page or a password manager, without printing it: `evnx get KENLY_QGEN_API_TOKEN --reveal | xclip -selection clipboard`.

- `KENLY_QGEN_LLM_KEY` protects the model endpoint. Without it, anyone who found the URL could use your GPU.
- `KENLY_QGEN_API_TOKEN` protects the job API. Kenly's server will hold this one in phase B.

Back `.env` up with `evnx backup` (encrypted), or keep the two values in your password manager. To rotate a token: `openssl rand -hex 32 | evnx set KENLY_QGEN_LLM_KEY --yes`, then `scripts/modal-secret.sh`, then `modal deploy modal_app.py` so new containers use it.

If the model is gated on Hugging Face, add `HF_TOKEN` the same way (`evnx set HF_TOKEN`) and add it to `KEYS` in `scripts/modal-secret.sh`. Qwen3 isn't gated.

## 3. Deploy

```bash
pip install -e ".[modal]"
modal deploy modal_app.py
```

Modal prints two URLs, possibly with a region in them (for example `…-serve.us-east.modal.run`):
- `https://<workspace>--kenly-qgen-serve.modal.run`: the model, an OpenAI-compatible endpoint;
- `https://<workspace>--kenly-qgen-api.modal.run`: the job API and its web page.

"(unauthenticated)" beside them means Modal itself doesn't ask for a login. The app checks its own tokens on every call. Put the model URL in `.env`: `evnx set KENLY_QGEN_LLM_URL=<serve URL> --yes`.

Modal answers a web request that takes over 150 seconds with a redirect to keep waiting, so always pass `-L` to curl. Without it, curl prints nothing.

The first request downloads the model weights (about 30 GB) into the `kenly-qgen-hf-cache` volume and starts vLLM. Expect **5–10 minutes** the first time. After that, a cold start takes 1–3 minutes, and the container stays warm for 10 minutes after the last call.

Check it:
```bash
curl https://<workspace>--kenly-qgen-api.modal.run/health
evnx run -- sh -c 'curl -sSL -m 900 -w "\nHTTP %{http_code}\n" "$KENLY_QGEN_LLM_URL/v1/models" -H "authorization: Bearer $KENLY_QGEN_LLM_KEY"'
```

## 4. Model and GPU

| Setting | Default | Notes |
|---|---|---|
| `KENLY_QGEN_MODEL` | `Qwen/Qwen3-14B` | Good at structured JSON and instruction following; Apache-2.0. Thinking mode is turned off per request |
| `KENLY_QGEN_GPU` | `L40S` (48 GB) | Fits the 14B model in bf16 with a 32k context |
| `KENLY_QGEN_VLLM` | `0.11.0` | Pin a version you have tested; check vLLM's release notes before upgrading |

Other sizes: `Qwen/Qwen3-8B` on an `A10G` is cheaper and faster but drafts weaker distractors. `Qwen/Qwen3-32B-AWQ` on an `L40S` gives better questions at a slower speed. Set these as environment variables when deploying, for example `KENLY_QGEN_MODEL=Qwen/Qwen3-8B KENLY_QGEN_GPU=A10G modal deploy modal_app.py`.

## 5. Cost (estimate; measure on the first evnx run)

A 70-question run makes roughly 15 planning and drafting calls plus about 80 short check calls. On an L40S, that's typically 10–20 minutes of GPU time, so a few US dollars per quiz at Modal's per-second GPU prices. Check Modal's pricing page for the current rate. Modal's free monthly credit covers several runs.

## 6. Limits built in

- At most 500 pages and at least 1 second between requests. The job API enforces these too.
- Private, loopback and cloud-metadata addresses are refused, including through redirects.
- The serve function is capped at 1 container, and jobs at 4, so a mistake can't run up a large bill.
- The job API compares tokens in constant time, and its docs and OpenAPI pages are turned off.
