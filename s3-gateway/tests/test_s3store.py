import io

import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from settings import Settings
from s3store import S3Store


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
def store(settings):
    with mock_aws():
        yield S3Store(settings)


def test_ensure_bucket_and_put_head_get(store):
    store.ensure_bucket()
    store.put("a/b/c.txt", io.BytesIO(b"hello"))
    h = store.head("a/b/c.txt")
    assert h is not None and h["content_length"] == 5
    body, headers = store.get("a/b/c.txt")
    assert body.read() == b"hello"
    assert int(headers["Content-Length"]) == 5


def test_head_missing_returns_none(store):
    store.ensure_bucket()
    assert store.head("nope") is None


def test_range_get(store):
    store.ensure_bucket()
    store.put("r.bin", io.BytesIO(b"0123456789"))
    body, headers = store.get("r.bin", byte_range="bytes=2-5")
    # bytes=2-5 is an inclusive range: 4 bytes ("2345") of "0123456789"
    assert body.read() == b"2345"
    assert headers["Content-Range"] == "bytes 2-5/10"


def test_unsatisfiable_range_raises(store):
    store.ensure_bucket()
    store.put("r.bin", io.BytesIO(b"123"))
    with pytest.raises(ClientError):
        store.get("r.bin", byte_range="bytes=100-200")


def test_empty_endpoint_url_starts(monkeypatch):
    """Контейнер стартует при пустом s3_endpoint_url (smoke-тест образа).

    boto3 не принимает endpoint_url="" — в этот момент должен
    передаваться None, иначе ValueError уже на этапе construction.
    """
    for k, v in {
        "S3GW_S3_ENDPOINT_URL": "",
        "S3GW_S3_BUCKET": "clearml",
        "S3GW_S3_ACCESS_KEY": "test",
        "S3GW_S3_SECRET_KEY": "test",
    }.items():
        monkeypatch.setenv(k, v)
    settings = Settings(_env_file=None)
    assert settings.s3_endpoint_url == ""

    store = S3Store(settings)
    # None -> стандартный AWS-эндпоинт; кастомного (пустого) endpoint нет.
    assert store._client.meta.endpoint_url.startswith("https://s3")
    assert not store._client.meta.config.s3.get("endpoint_url")


def test_empty_endpoint_url_warns(monkeypatch, caplog):
    """Minor (e): тихий fallback на AWS endpoint должен логировать WARNING."""
    for k, v in {
        "S3GW_S3_ENDPOINT_URL": "",
        "S3GW_S3_BUCKET": "clearml",
        "S3GW_S3_ACCESS_KEY": "test",
        "S3GW_S3_SECRET_KEY": "test",
    }.items():
        monkeypatch.setenv(k, v)
    settings = Settings(_env_file=None)
    import logging

    with caplog.at_level(logging.WARNING, logger="s3store"):
        S3Store(settings)
    warnings = [r for r in caplog.records
                if r.levelname == "WARNING" and "s3_endpoint_url" in r.getMessage()]
    assert warnings, "empty s3_endpoint_url must log a WARNING in s3store"


def test_list_and_delete_prefix(store):
    store.ensure_bucket()
    for k in ("d/1.txt", "d/sub/2.txt", "other/3.txt"):
        store.put(k, io.BytesIO(b"x"))
    keys = store.list_prefix("d/")
    assert sorted(keys) == ["d/1.txt", "d/sub/2.txt"]
    assert store.delete_keys(keys) == 2
    assert store.head("d/1.txt") is None
    assert store.head("other/3.txt") is not None