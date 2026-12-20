import io
import json

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from settings import Settings
from s3store import S3Store
from routes import create_app
import auth as auth_module


class FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, time, value):
        self.store[key] = value


class FakeSession:
    # управляется тестами: (status_code, json_payload)
    response = (200, {"data": {"valid": False, "msg": "invalid"}})

    def send_request(self, **kwargs):
        return self

    @property
    def status_code(self):
        return self.response[0]

    def json(self):
        return self.response[1]


@pytest.fixture
def auth_client(monkeypatch):
    # Сброс class-attribute: тесты не должны зависеть от порядка.
    FakeSession.response = (200, {"data": {"valid": False, "msg": "invalid"}})
    for k, v in {
        "S3GW_S3_ENDPOINT_URL": "http://rustfs:9000",
        "S3GW_S3_BUCKET": "clearml",
        "S3GW_S3_ACCESS_KEY": "test",
        "S3GW_S3_SECRET_KEY": "test",
        "S3GW_AUTH_ENABLED": "true",
        "S3GW_API_SERVER_HOST": "http://apiserver:8008",
        "S3GW_SERVICE_USER_KEY": "key",
        "S3GW_SERVICE_SECRET_KEY": "secret",
    }.items():
        monkeypatch.setenv(k, v)
    settings = Settings(_env_file=None)
    with mock_aws():
        store = S3Store(settings)
        store.ensure_bucket()
        fake_redis = FakeRedis()
        fake_redis.store["token_good-token"] = json.dumps(
            {"company": "default", "user": "u"}
        )
        handler = auth_module.AuthHandler(settings, fake_redis)
        handler._make_session = lambda: FakeSession()
        app = create_app(settings, store, auth=handler)
        yield TestClient(app), store, fake_redis


def test_upload_without_token_401(auth_client):
    c, _, _ = auth_client
    r = c.post("/", files={"a.txt": io.BytesIO(b"x")})
    assert r.status_code == 401


def test_upload_with_valid_token(auth_client):
    c, store, _ = auth_client
    r = c.post("/", files={"a.txt": io.BytesIO(b"x")},
               headers={"Authorization": "Bearer good-token"})
    assert r.status_code == 200
    assert store.head("a.txt") is not None


def test_non_bearer_header_401(auth_client):
    c, _, _ = auth_client
    r = c.post("/", files={"a.txt": io.BytesIO(b"x")},
               headers={"Authorization": "Basic abc"})
    assert r.status_code == 401


def test_cookie_token_accepted(auth_client):
    c, _, _ = auth_client
    r = c.post("/", files={"a.txt": io.BytesIO(b"x")},
               headers={"Cookie": "clearml_token_basic=good-token"})
    assert r.status_code == 200


def test_invalid_token_from_apiserver_401(auth_client):
    c, _, _ = auth_client
    FakeSession.response = (200, {"data": {"valid": False, "msg": "invalid"}})
    r = c.post("/", files={"a.txt": io.BytesIO(b"x")},
               headers={"Authorization": "Bearer bad-token"})
    assert r.status_code == 401


def test_apiserver_500_propagates(auth_client):
    c, _, _ = auth_client
    FakeSession.response = (500, {})
    r = c.post("/", files={"a.txt": io.BytesIO(b"x")},
               headers={"Authorization": "Bearer bad-token"})
    assert r.status_code == 500


def test_valid_token_from_apiserver_cached(auth_client):
    c, _, fake_redis = auth_client
    FakeSession.response = (200, {"data": {"valid": True, "company": "default",
                                           "user": "u"}})
    r = c.post("/", files={"a.txt": io.BytesIO(b"x")},
               headers={"Authorization": "Bearer fresh-token"})
    assert r.status_code == 200
    # токен закеширован в redis
    assert "token_fresh-token" in fake_redis.store


def test_ping_without_token_ok(auth_client):
    c, _, _ = auth_client
    assert c.get("/").status_code == 200


def test_ping_with_invalid_token_401(auth_client):
    c, _, _ = auth_client
    FakeSession.response = (200, {"data": {"valid": False}})
    assert c.get("/", headers={"Authorization": "Bearer bad"}).status_code == 401


def test_invalid_token_logs_error(auth_client, caplog):
    c, _, _ = auth_client
    FakeSession.response = (200, {"data": {"valid": False, "msg": "invalid"}})
    r = c.post("/", files={"a.txt": io.BytesIO(b"x")},
               headers={"Authorization": "Bearer bad-token"})
    assert r.status_code == 401
    error_records = [rec for rec in caplog.records
                     if rec.levelname == "ERROR" and rec.name == "auth"]
    assert error_records, "invalid-token branch must log an ERROR in auth.py"
