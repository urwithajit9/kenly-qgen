"""kenly-qgen on Modal (https://modal.com).

Two parts:
  1. `serve`  — an open model behind vLLM's OpenAI-compatible API, on one GPU. Scales to zero when idle.
  2. `api`    — a small HTTPS API for jobs: POST /jobs starts a generation (runs `generate` on CPU, which
               calls `serve`), GET /jobs/{id} returns its status and, when done, the draft Markdown and report.
               This is what Kenly's admin will call in plan 7 phase B.

Deploy:
  modal secret create kenly-qgen KENLY_QGEN_LLM_KEY=<long random> KENLY_QGEN_API_TOKEN=<long random>
  modal deploy modal_app.py

Both endpoints require `Authorization: Bearer <token>`: the model with KENLY_QGEN_LLM_KEY, the job API with
KENLY_QGEN_API_TOKEN. Keep them different: the job API token is the one Kenly's server will hold.
"""
import os
import subprocess
from pathlib import Path

import modal

APP_NAME = "kenly-qgen"
# One model drafts and checks. Qwen3-14B fits one L40S (48 GB) in bf16 with room for a 32k context.
# Change MODEL and GPU together; see docs/MODAL.md for other sizes.
MODEL = os.environ.get("KENLY_QGEN_MODEL", "Qwen/Qwen3-14B")
GPU = os.environ.get("KENLY_QGEN_GPU", "L40S")
VLLM_VERSION = os.environ.get("KENLY_QGEN_VLLM", "0.11.0")
# Context length: 32k fits a 14B model on 48 GB; smaller GPUs get 16k.
MAX_LEN = int(os.environ.get("KENLY_QGEN_MAX_LEN", "32768" if GPU in ("L40S", "A100", "A100-80GB", "H100") else "16384"))
PORT = 8000
MINUTES = 60

app = modal.App(APP_NAME)
# Deploy fails early, with a clear message, if a key is missing from the secret.
secret = modal.Secret.from_name("kenly-qgen", required_keys=["KENLY_QGEN_LLM_KEY", "KENLY_QGEN_API_TOKEN"])
hf_cache = modal.Volume.from_name("kenly-qgen-hf-cache", create_if_missing=True)
vllm_cache = modal.Volume.from_name("kenly-qgen-vllm-cache", create_if_missing=True)
# A saved copy of each site, reused for 24 h only where the site answers 304 Not Modified.
crawl_cache = modal.Volume.from_name("kenly-qgen-crawl", create_if_missing=True)
# Live progress per job id, for GET /jobs/{id} while a run is going.
progress_store = modal.Dict.from_name("kenly-qgen-progress", create_if_missing=True)
CRAWL_DIR = "/crawl"

vllm_image = (
    modal.Image.debian_slim(python_version="3.12")
    # vLLM 0.11 calls tokenizer APIs that transformers 5 removed; keep them in step when changing VLLM_VERSION.
    .uv_pip_install(f"vllm=={VLLM_VERSION}", "transformers>=4.56,<5", "huggingface_hub")
    # Bake the deploy-time choice into the image: containers re-import this file without the
    # deployer's environment, and must load the same model the GPU was sized for.
    .env({"HF_XET_HIGH_PERFORMANCE": "1", "KENLY_QGEN_MODEL": MODEL, "KENLY_QGEN_GPU": GPU})
)

job_image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install("httpx>=0.27", "beautifulsoup4>=4.12", "pydantic>=2.7", "fastapi[standard]>=0.115")
    .env({"KENLY_QGEN_MODEL": MODEL, "KENLY_QGEN_GPU": GPU})
    # Ship the package source itself, so `modal deploy` works from any Python, installed or not.
    .add_local_dir(Path(__file__).parent / "src" / "kenly_qgen", remote_path="/root/kenly_qgen")
)


@app.function(
    image=vllm_image,
    gpu=GPU,
    secrets=[secret],
    volumes={"/root/.cache/huggingface": hf_cache, "/root/.cache/vllm": vllm_cache},
    scaledown_window=2 * MINUTES,  # warm between the calls of one run, then scale to zero (idle GPU time is billed)
    timeout=30 * MINUTES,
    max_containers=1,
)
@modal.concurrent(max_inputs=16)
@modal.web_server(port=PORT, startup_timeout=15 * MINUTES)
def serve():
    cmd = [
        "vllm", "serve", MODEL,
        "--served-model-name", MODEL,
        "--host", "0.0.0.0", "--port", str(PORT),
        "--max-model-len", str(MAX_LEN),
        "--gpu-memory-utilization", "0.92",
        "--enable-prefix-caching",  # the system prompts repeat on every call
    ]
    # The key goes in through VLLM_API_KEY, never as --api-key: vLLM logs its command-line arguments.
    env = {**os.environ, "VLLM_API_KEY": os.environ["KENLY_QGEN_LLM_KEY"]}
    subprocess.Popen(cmd, env=env)


@app.function(image=job_image, secrets=[secret], timeout=3 * 60 * MINUTES, max_containers=4, volumes={CRAWL_DIR: crawl_cache})
def generate(payload: dict) -> dict:
    """Run one job. Calls the model through `serve`'s public URL with its API key."""
    from kenly_qgen.collect import CrawlCache
    from kenly_qgen.llm import OpenAICompatible
    from kenly_qgen.output import rejected_json
    from kenly_qgen.pipeline import DEFAULT_TARGETS, Job, run
    from kenly_qgen.progress import Progress

    targets = dict(zip(DEFAULT_TARGETS, payload.get("counts") or DEFAULT_TARGETS.values()))
    job = Job(
        url=payload["url"],
        kind=payload.get("kind", "tool"),
        subject=payload.get("subject", ""),
        prefix=payload.get("prefix", "gen"),
        targets=targets,
        products=payload.get("products", []),
        existing_markdown=payload.get("existing_markdown", ""),
        max_pages=min(int(payload.get("max_pages", 500)), 500),
        delay=max(float(payload.get("delay", 1.0)), 1.0),  # never faster than one request a second
        fresh=bool(payload.get("fresh", False)),
    )
    job_id = modal.current_function_call_id()

    def sink(snapshot: dict) -> None:
        progress_store[job_id] = snapshot

    progress = Progress(sink=sink)
    extra = {"chat_template_kwargs": {"enable_thinking": False}} if "qwen3" in MODEL.lower() else None
    llm = OpenAICompatible(serve.get_web_url(), MODEL, os.environ["KENLY_QGEN_LLM_KEY"], extra=extra)
    crawl_cache.reload()
    res = run(job, llm, progress=progress, cache=CrawlCache(CRAWL_DIR))
    crawl_cache.commit()
    return {"markdown": res.markdown, "report": res.report, "rejected": rejected_json(res.verified), "progress": progress.snapshot()}


@app.function(image=job_image, secrets=[secret])
@modal.asgi_app()
def api():
    return build_api(lambda payload: generate.spawn(payload).object_id, progress_store.get)


def build_api(spawn, progress_of=lambda job_id: None):
    """The job API as a FastAPI app; `spawn(payload) -> job id` starts a run (Modal in production, a stub
    in tests), and `progress_of(job id)` returns the latest progress snapshot, if any."""
    import hmac

    from fastapi import Depends, FastAPI, Header, HTTPException
    from fastapi.responses import HTMLResponse
    from pydantic import BaseModel, Field, HttpUrl

    from kenly_qgen.webui import CSP, PAGE

    web = FastAPI(title="kenly-qgen", docs_url=None, redoc_url=None, openapi_url=None)

    def auth(authorization: str = Header(default="")) -> None:
        want = os.environ.get("KENLY_QGEN_API_TOKEN", "")
        got = authorization.removeprefix("Bearer ").strip()
        if not want or not hmac.compare_digest(got.encode(), want.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    class JobIn(BaseModel):
        url: HttpUrl
        kind: str = Field(default="tool", pattern="^(tool|domain)$")
        subject: str = Field(default="", max_length=120)
        prefix: str = Field(default="gen", pattern="^[a-z0-9-]{1,24}$")
        counts: list[int] = Field(default=[15, 24, 30], min_length=3, max_length=3)
        products: list[str] = Field(default=[], max_length=20)
        existing_markdown: str = Field(default="", max_length=500_000)
        max_pages: int = Field(default=500, ge=1, le=500)
        fresh: bool = False  # ignore the saved copy of the site

    @web.post("/jobs", status_code=202, dependencies=[Depends(auth)])
    def start(job: JobIn) -> dict:
        if any(c < 0 or c > 60 for c in job.counts):
            raise HTTPException(status_code=422, detail="counts must be 0–60")
        return {"id": spawn(job.model_dump(mode="json"))}

    @web.get("/jobs/{job_id}", dependencies=[Depends(auth)])
    def status(job_id: str) -> dict:
        try:
            call = modal.FunctionCall.from_id(job_id)
            result = call.get(timeout=0)
        except TimeoutError:
            try:
                progress = progress_of(job_id)
            except Exception:
                progress = None
            return {"id": job_id, "status": "running", "progress": progress}
        except modal.exception.NotFoundError:
            raise HTTPException(status_code=404, detail="no such job") from None
        except Exception as e:  # the job itself failed
            return {"id": job_id, "status": "failed", "error": str(e)[:500]}
        return {"id": job_id, "status": "done", **result}

    @web.get("/", response_class=HTMLResponse, include_in_schema=False)
    def ui() -> HTMLResponse:
        # The page itself is public and holds no secret; every job call needs the token.
        return HTMLResponse(PAGE, headers={"content-security-policy": CSP, "x-content-type-options": "nosniff", "referrer-policy": "no-referrer"})

    @web.get("/health")
    def health() -> dict:
        return {"ok": True, "model": MODEL}

    return web
