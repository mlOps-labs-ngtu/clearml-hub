import json
from pathlib import Path

from settings import Settings, JsonConfigSource


def test_defaults():
    s = Settings(_env_file=None)
    assert s.port == 8081
    assert s.s3_bucket == "clearml"
    assert s.s3_path_style is True
    assert s.auth_enabled is True
    assert s.auth_cookie_names == ["clearml_token_basic"]
    assert s.cache_timeout_sec == 300
    assert s.cors_origins == "*"


def test_env_override(monkeypatch):
    monkeypatch.setenv("S3GW_PORT", "9999")
    monkeypatch.setenv("S3GW_S3_BUCKET", "mybucket")
    s = Settings(_env_file=None)
    assert s.port == 9999
    assert s.s3_bucket == "mybucket"


def test_json_file_source(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"port": 7777, "s3": {"bucket": "jsonbucket"}}))
    monkeypatch.setenv("S3GW_CONFIG_FILE", str(cfg))
    s = Settings(_env_file=None)
    assert s.port == 7777
    assert s.s3_bucket == "jsonbucket"


def test_env_beats_json(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"port": 7777}))
    monkeypatch.setenv("S3GW_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("S3GW_PORT", "8888")
    s = Settings(_env_file=None)
    assert s.port == 8888


def test_config_json_keys_all_mapped():
    """Каждый ключ shipped config.json (после _flatten) — поле Settings."""
    cfg_path = Path(__file__).resolve().parent.parent / "config.json"
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    flat = JsonConfigSource._flatten(raw)
    unmapped = sorted(k for k in flat if k not in Settings.model_fields)
    assert not unmapped, f"keys not in Settings.model_fields: {unmapped}"
