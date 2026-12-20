"""The job API's auth and validation, without Modal (skipped when modal/fastapi are not installed)."""
import pytest

modal = pytest.importorskip("modal")
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import modal_app  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("KENLY_QGEN_API_TOKEN", "t0ken")

    return TestClient(modal_app.build_api(lambda payload: "fc-123"))


def test_jobs_need_the_token(client):
    assert client.post("/jobs", json={"url": "https://docs.evnx.dev"}).status_code == 401
    assert client.post("/jobs", json={"url": "https://docs.evnx.dev"}, headers={"authorization": "Bearer nope"}).status_code == 401
    r = client.post("/jobs", json={"url": "https://docs.evnx.dev", "prefix": "evnx"}, headers={"authorization": "Bearer t0ken"})
    assert r.status_code == 202 and r.json() == {"id": "fc-123"}


def test_jobs_validate_input(client):
    h = {"authorization": "Bearer t0ken"}
    assert client.post("/jobs", json={"url": "ftp://x"}, headers=h).status_code == 422
    assert client.post("/jobs", json={"url": "https://x.dev", "kind": "other"}, headers=h).status_code == 422
    assert client.post("/jobs", json={"url": "https://x.dev", "max_pages": 5000}, headers=h).status_code == 422
    assert client.post("/jobs", json={"url": "https://x.dev", "counts": [1, 2, 999]}, headers=h).status_code == 422
    assert client.get("/docs").status_code == 404
    assert client.get("/health").json()["ok"] is True


def test_web_page_is_served_with_a_strict_policy_and_no_secret(client):
    r = client.get("/")
    assert r.status_code == 200 and "kenly-qgen" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "connect-src 'self'" in r.headers["content-security-policy"]
    assert "t0ken" not in r.text
    assert "innerHTML" not in r.text  # results are shown as text only


def test_model_key_is_never_a_command_line_argument():
    """vLLM logs its arguments; the key must arrive through VLLM_API_KEY instead."""
    src = open(modal_app.__file__).read()
    assert '"--api-key"' not in src
    assert '"VLLM_API_KEY"' in src
