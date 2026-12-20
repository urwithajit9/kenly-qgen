"""The model behind the pipeline: any OpenAI-compatible chat endpoint.

On Modal, `modal_app.py` serves an open model with vLLM, which speaks this API, so the same client
works for the Modal deployment, a local vLLM/Ollama server, or a hosted provider.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Protocol

import httpx


class LLM(Protocol):
    def complete(self, system: str, user: str, *, schema: dict[str, Any] | None = None, temperature: float = 0.2) -> str: ...


class LLMError(RuntimeError):
    pass


class OpenAICompatible:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        client: httpx.Client | None = None,
        retries: int = 3,
        extra: dict[str, Any] | None = None,
    ):
        self.url = base_url.rstrip("/") + ("/chat/completions" if base_url.rstrip("/").endswith("/v1") else "/v1/chat/completions")
        self.model = model
        # Modal answers a request that runs past 150 s with a 303 to a result URL; following it (as a GET)
        # keeps waiting for the same call. A cold start or a long completion would fail without this.
        self.client = client or httpx.Client(timeout=300, follow_redirects=True, max_redirects=20)
        self.headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        self.retries = retries
        # Sent with every request, e.g. {"chat_template_kwargs": {"enable_thinking": False}} for Qwen3 on vLLM.
        self.extra = extra or {}

    def complete(self, system: str, user: str, *, schema: dict[str, Any] | None = None, temperature: float = 0.2) -> str:
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            **self.extra,
        }
        if schema is not None:
            # vLLM and most providers constrain decoding to this schema ("structured outputs").
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "out", "schema": schema, "strict": True}}
        last = ""
        for attempt in range(self.retries + 1):
            try:
                r = self.client.post(self.url, json=body, headers=self.headers)
            except httpx.HTTPError as e:
                last = str(e)
            else:
                if r.status_code == 200:
                    return r.json()["choices"][0]["message"]["content"] or ""
                last = f"HTTP {r.status_code}: {r.text[:300]}"
                if r.status_code not in (408, 429, 500, 502, 503, 504):
                    break
            time.sleep(min(30, 2**attempt))  # a cold Modal container can take a minute to answer
        raise LLMError(last)


def parse_json(text: str) -> Any:
    """JSON from a model reply: tolerates code fences, a <think> block and text around the object."""
    t = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for open_, close in (("{", "}"), ("[", "]")):
        i, j = t.find(open_), t.rfind(close)
        if i != -1 and j > i:
            try:
                return json.loads(t[i : j + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError(f"reply is not JSON: {text[:200]}")
