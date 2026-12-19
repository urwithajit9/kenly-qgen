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
