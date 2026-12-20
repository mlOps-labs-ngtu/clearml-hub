"""Sanctioned minors: server-заголовок, HEAD, gzip Content-Type."""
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


# --- a. server: clearml на каждом ответе (оригинальный after_request) ---

def test_server_header_on_ok_response(client):
    c, _ = client
    assert c.get("/").headers["server"] == "clearml"


def test_server_header_on_error_response(client):
    c, _ = client
    r = c.get("/nope.txt")
    assert r.status_code == 404
    assert r.headers["server"] == "clearml"


# --- Important 1: HEAD на download-маршруте (exists_file клиента) ---

def test_head_existing_200_empty_body(client):
    c, store = client
    store.put("h/f.txt", io.BytesIO(b"content"))
    r = c.head("/h/f.txt")
    assert r.status_code == 200
    assert r.content == b""


def test_head_missing_404(client):
    c, _ = client
    assert c.head("/nope.txt").status_code == 404


# --- b. gzip-encoding -> application/octet-stream (оригинал download()) ---

def test_download_gz_file_octet_stream(client):
    c, store = client
    store.put("a.txt.gz", io.BytesIO(b"\x1f\x8b"))
    r = c.get("/a.txt.gz")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"


def test_download_unknown_extension_octet_stream(client):
    c, store = client
    store.put("weird.zzz", io.BytesIO(b"x"))
    r = c.get("/weird.zzz")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"


def test_download_txt_still_text_plain(client):
    c, store = client
    store.put("a.txt", io.BytesIO(b"x"))
    r = c.get("/a.txt")
    assert r.headers["content-type"] == "text/plain; charset=utf-8"