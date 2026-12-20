import io

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from settings import Settings
from s3store import S3Store
from routes import create_app


@pytest.fixture
def settings(monkeypatch):
    for k, v in {
        "S3GW_S3_ENDPOINT_URL": "http://rustfs:9000",
        "S3GW_S3_BUCKET": "clearml",
        "S3GW_S3_ACCESS_KEY": "test",
        "S3GW_S3_SECRET_KEY": "test",
        "S3GW_AUTH_ENABLED": "false",
    }.items():
        monkeypatch.setenv(k, v)
    return Settings(_env_file=None)


@pytest.fixture
def client(settings):
    with mock_aws():
        store = S3Store(settings)
        store.ensure_bucket()
        app = create_app(settings, store)
        yield TestClient(app), store


def test_delete_existing(client):
    c, store = client
    store.put("x/1.txt", io.BytesIO(b"a"))
    r = c.delete("/x/1.txt")
    assert r.status_code == 200
    assert r.json() == "x/1.txt"
    assert store.head("x/1.txt") is None


def test_delete_missing_404(client):
    c, _ = client
    r = c.delete("/nope.txt")
    assert r.status_code == 404
    assert "not found" in r.text


def test_delete_many_files_and_prefix(client):
    c, store = client
    store.put("p/1.txt", io.BytesIO(b"a"))
    store.put("p/sub/2.txt", io.BytesIO(b"b"))
    store.put("q/3.txt", io.BytesIO(b"c"))
    r = c.post("/delete_many", json={"files": ["p/1.txt", "p/sub", "missing"]})
    assert r.status_code == 200
    data = r.json()
    assert "p/1.txt" in data["deleted"]
    assert "p/sub" in data["deleted"]          # каталог = префикс
    assert data["errors"].get("missing") == "Not found"
    assert store.head("q/3.txt") is not None   # цел осталось


def test_delete_many_empty_path_error(client):
    c, _ = client
    r = c.post("/delete_many", json={"files": ["", "  "]})
    data = r.json()
    assert len(data["errors"]) == 2


def test_delete_many_traversal_error(client):
    c, _ = client
    r = c.post("/delete_many", json={"files": ["../evil"]})
    assert "../evil" in r.json()["errors"]