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


def test_upload_single_file(client):
    c, store = client
    r = c.post("/", files={"default/proj/task/art.txt": io.BytesIO(b"data")})
    assert r.status_code == 200
    assert r.json() == ["default/proj/task/art.txt"]
    body, _ = store.get("default/proj/task/art.txt")
    assert body.read() == b"data"


def test_upload_multiple_files(client):
    c, store = client
    r = c.post("/", files={
        "a/1.txt": io.BytesIO(b"one"),
        "b/2.txt": io.BytesIO(b"two"),
    })
    assert r.status_code == 200
    assert sorted(r.json()) == ["a/1.txt", "b/2.txt"]


def test_upload_empty_file(client):
    c, store = client
    r = c.post("/", files={"empty.txt": io.BytesIO(b"")})
    assert r.status_code == 200
    body, _ = store.get("empty.txt")
    assert body.read() == b""


def test_upload_leading_slash_stripped(client):
    c, store = client
    r = c.post("/", files={"/lead/x.txt": io.BytesIO(b"x")})
    assert r.json() == ["lead/x.txt"]
    assert store.head("lead/x.txt") is not None


def test_upload_path_traversal_rejected(client):
    c, store = client
    r = c.post("/", files={"../evil.txt": io.BytesIO(b"x")})
    assert r.status_code == 404
    assert store.head("../evil.txt") is None


def test_upload_traversal_no_partial_write(client):
    c, store = client
    r = c.post("/", files={
        "ok/1.txt": io.BytesIO(b"one"),
        "../evil.txt": io.BytesIO(b"two"),
    })
    assert r.status_code == 404
    assert store.head("ok/1.txt") is None


def test_upload_empty_field_name_skipped(client):
    """Оригинал upload(): `if not filename: continue` — пустое имя поля
    пропускается, остальные файлы сохраняются (не 404 на весь запрос)."""
    c, store = client
    body = (
        b"--bnd\r\n"
        b'Content-Disposition: form-data; name=""; filename=""\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
        b"junk\r\n"
        b"--bnd\r\n"
        b'Content-Disposition: form-data; name="ok.txt"; filename="ok.txt"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
        b"kept\r\n"
        b"--bnd--\r\n"
    )
    r = c.post(
        "/",
        content=body,
        headers={"Content-Type": "multipart/form-data; boundary=bnd"},
    )
    assert r.status_code == 200
    assert r.json() == ["ok.txt"]
    body, _ = store.get("ok.txt")
    assert body.read() == b"kept"


def test_upload_content_encoding_415(client):
    c, _ = client
    r = c.post("/", content=b"x", headers={"Content-Encoding": "gzip"})
    assert r.status_code == 415


def test_cors_preflight(client):
    c, _ = client
    r = c.options("/", headers={
        "Origin": "http://example.com",
        "Access-Control-Request-Method": "POST",
    })
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "*"


def test_upload_max_size_413(monkeypatch):
    monkeypatch.setenv("S3GW_MAX_UPLOAD_SIZE_MB", "1")
    monkeypatch.setenv("S3GW_S3_ENDPOINT_URL", "http://rustfs:9000")
    with mock_aws():
        s = Settings(_env_file=None)
        st = S3Store(s)
        st.ensure_bucket()
        c = TestClient(create_app(s, st))
        r = c.post("/", files={"big.bin": io.BytesIO(b"x" * (2 * 1024 * 1024))})
    assert r.status_code == 413