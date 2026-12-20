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
    # Оригинал: json.dumps(str(path)) — сырой путь из маршрута (без /).
    assert r.json() == "x/1.txt"
    assert store.head("x/1.txt") is None


def test_delete_missing_404(client):
    c, _ = client
    r = c.delete("/nope.txt")
    assert r.status_code == 404
    assert "not found" in r.text


def test_delete_many_structure(client):
    """Точная структура ответа batch_delete() оригинала:
    deleted = {raw_file: unquoted_path}, errors = {msg: [raw_files]}.
    """
    c, store = client
    store.put("p/1.txt", io.BytesIO(b"a"))
    store.put("p/sub/2.txt", io.BytesIO(b"b"))
    store.put("q/3.txt", io.BytesIO(b"c"))
    r = c.post("/delete_many", json={"files": ["p/1.txt", "p/sub", "missing"]})
    assert r.status_code == 200
    assert r.json() == {
        "deleted": {"p/1.txt": "p/1.txt", "p/sub": "p/sub"},
        "errors": {"Not found": ["missing"]},
    }
    assert store.head("q/3.txt") is not None  # цел остался


def test_delete_many_urlencoded_deleted_key(client):
    """deleted ключуется сырой (unquote-не сделанной) записью, как в оригинале."""
    c, store = client
    store.put("p/1.txt", io.BytesIO(b"a"))
    r = c.post("/delete_many", json={"files": ["p%2F1.txt"]})
    assert r.status_code == 200
    assert r.json() == {"deleted": {"p%2F1.txt": "p/1.txt"}, "errors": {}}


def test_delete_many_empty_path_error(client):
    c, _ = client
    r = c.post("/delete_many", json={"files": ["", "  "]})
    assert r.status_code == 200
    # Точная семантика оригинала: `if not path or not path.strip("/")` —
    # "" попадает в "Empty path not allowed"; "  " — truthy, safe_join
    # его принимает, объекта нет -> "Not found" (не падает, не удаляет).
    assert r.json() == {
        "deleted": {},
        "errors": {
            "Empty path not allowed": [""],
            "Not found": ["  "],
        },
    }


def test_delete_many_traversal_error(client):
    c, _ = client
    r = c.post("/delete_many", json={"files": ["../evil"]})
    assert r.status_code == 200
    assert r.json() == {"deleted": {}, "errors": {"Not found": ["../evil"]}}


def test_delete_many_missing_body_400(client):
    c, _ = client
    r = c.post("/delete_many", json=None)
    assert r.status_code == 400
    assert r.text == "Json payload is missing"


def test_delete_many_body_empty_dict_400(client):
    c, _ = client
    r = c.post("/delete_many", json={})
    assert r.status_code == 400
    # Оригинал: `if not body` срабатывает раньше `files` — пустой dict falsy.
    assert r.text == "Json payload is missing"


def test_delete_many_files_missing_400(client):
    c, _ = client
    r = c.post("/delete_many", json={"other": 1})
    assert r.status_code == 400
    assert r.text == "files are missing"


def test_delete_many_files_empty_400(client):
    c, _ = client
    r = c.post("/delete_many", json={"files": []})
    assert r.status_code == 400
    assert r.text == "files are missing"


def test_delete_many_malformed_json_400(client):
    c, _ = client
    r = c.post(
        "/delete_many",
        content=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400
    assert r.text == "Json payload is missing"


def test_delete_many_files_not_list_400(client):
    c, _ = client
    r = c.post("/delete_many", json={"files": 5})
    assert r.status_code == 400
    assert r.text == "files are missing"


def test_delete_many_files_string_400(client):
    c, _ = client
    r = c.post("/delete_many", json={"files": "abc"})
    assert r.status_code == 400
    assert r.text == "files are missing"
