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


def test_download_existing(client):
    c, store = client
    store.put("d/file.txt", io.BytesIO(b"content"))
    r = c.get("/d/file.txt")
    assert r.status_code == 200
    assert r.content == b"content"
    assert r.headers["cache-control"] == "public, max-age=300"


def test_download_missing_404(client):
    c, _ = client
    assert c.get("/nope.txt").status_code == 404


def test_download_range(client):
    c, store = client
    store.put("f.bin", io.BytesIO(b"0123456789"))
    r = c.get("/f.bin", headers={"Range": "bytes=2-5"})
    assert r.status_code == 206
    # Range is inclusive: bytes=2-5 of "0123456789" is 4 bytes (controller ruling).
    assert r.content == b"2345"
    assert r.headers["content-range"] == "bytes 2-5/10"


def test_download_range_suffix(client):
    c, store = client
    store.put("f.bin", io.BytesIO(b"0123456789"))
    r = c.get("/f.bin", headers={"Range": "bytes=-3"})
    assert r.status_code == 206
    assert r.content == b"789"
    assert r.headers["content-range"] == "bytes 7-9/10"


def test_download_unsatisfiable_range_416(client):
    c, store = client
    store.put("f.bin", io.BytesIO(b"123"))
    assert c.get("/f.bin", headers={"Range": "bytes=100-200"}).status_code == 416


def test_download_attachment(client):
    c, store = client
    store.put("d/file.txt", io.BytesIO(b"x"))
    r = c.get("/d/file.txt?download")
    assert "attachment" in r.headers["content-disposition"]


def test_download_traversal_404(client):
    c, _ = client
    assert c.get("/../etc/passwd").status_code in (400, 404)
