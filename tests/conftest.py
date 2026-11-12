import os
import tempfile

import pytest

_DB = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ.update(MOCK_LLM="1", BACKOFF_BASE_S="0", DATABASE_PATH=_DB, ALLOW_FAULT_INJECTION="1")

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402

REF = "2026-11-12"   # a Thursday; every test resolves relative dates against it


@pytest.fixture(scope="session")
def client():
    return TestClient(main.app)


@pytest.fixture(autouse=True)
def fresh_circuits():
    for c in main.gateway.circuit.values():
        c.update(failures=0, open_until=0.0)
    yield


def login(client, username):
    tok = client.post("/api/login", json={"username": username, "password": "demo123"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def submit(client, headers, text, **extra):
    r = client.post("/api/claims", json={"text": text, "reference_date": REF, **extra}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["claim"]


def stages(claim):
    return {s["stage"]: s for s in claim["workflow"]}
