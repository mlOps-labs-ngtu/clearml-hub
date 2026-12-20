# S3-шлюз вместо fileserver — Implementation Plan (фаза 1)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Сервис `s3-gateway`, эмулирующий HTTP API fileserver ClearML 2.4.0 поверх S3-совместимого RustFS, с конфигурацией через pydantic-settings и зависимостями через poetry.

**Architecture:** FastAPI-приложение повторяет эндпоинты `fileserver/fileserver.py` (ping, multipart-upload, download с Range, delete, delete_many) и логику `fileserver/auth.py` (Bearer/cookie → redis-кэш → apiserver `auth.validate_token`). Хранилище — boto3-клиент к RustFS (path-style). Все байты стримятся, в память целиком не буферизуются.

**Tech Stack:** Python 3.13/3.14, FastAPI, uvicorn, boto3, redis-py, python-multipart, pydantic-settings, clearml (Session для валидации токенов), pytest + moto (тесты).

**Spec:** `docs/superpowers/specs/2026-12-20-clearml-s3-gateway-design.md`

## Global Constraints

- Python `>=3.13,<3.15` (уже в `s3-gateway/pyproject.toml`); образ — `python:3.14-slim-bookworm`.
- Зависимости — только через poetry (`poetry add ...`); в проекте уже есть `clearml`, `fastapi`, `pydantic`, `pydantic-settings`.
- Конфигурация — только через pydantic-settings: env с префиксом `S3GW_` → опциональный `config.json` → дефолты. Секреты (access/secret key, service keys, redis password) — только из env, в `config.json` не дублируются.
- Порт по умолчанию `8081` (совпадает с fileserver).
- Код — в `s3-gateway/src/` (Dockerfile копирует `src/` в `/opt/app`, запуск `python app.py`, `PYTHONPATH=/opt/app`).
- Не менять файлы compose и другие каталоги репозитория — это фаза 2.
- Тесты: `pytest` из каталога `s3-gateway/`, S3 мокируется через `moto`.
- Эмуляция API — 1-в-1 по поведению оригинала (коды, тела ответов, заголовки); оригинал: `fileserver/fileserver.py`, `fileserver/auth.py`, `fileserver/config/default/fileserver.conf` (локально склонирован в `/tmp/clearml-server-src`, можно перечитать).

## Review Focus

1. Path traversal: имя поля multipart или URL-путь с `..`/абсолютным префиксом — не должен выходить за корень бакета (оригинал использует `safe_join` и отдаёт 404). Тесты: Task 3 (upload), Task 4 (GET), Task 5 (DELETE).
2. Диапазонные запросы: suffix-Range (`bytes=-500`) и unsatisfiable Range → 416, а не 500/200. Тест: Task 4.
3. `delete_many`: путь-«каталог» (префикс) и несуществующий путь должны попадать в `deleted`/`errors` соответственно, пустая строка — ошибка. Тест: Task 5.
4. Авторизация: не-Bearer `Authorization` → 401; невалидный токен от apiserver → 401; apiserver недоступен/500 → 500; ping без токена → 200, ping с невалидным токеном → 401. Тест: Task 6.
5. Загрузка: несколько файлов в одном POST и пустой файл — оба сохраняются, ответ — список всех путей. Тест: Task 3.

---

### Task 1: Каркас, зависимости, настройки (pydantic-settings)

**Files:**
- Modify: `s3-gateway/pyproject.toml`
- Create: `s3-gateway/config.json`
- Create: `s3-gateway/src/settings.py`
- Create: `s3-gateway/src/app.py` (заглушка)
- Create: `s3-gateway/tests/conftest.py`, `s3-gateway/tests/test_settings.py`

**Interfaces:**
- Consumes: —
- Produces: `src/settings.py::Settings` — pydantic-settings модель со всеми полями (см. шаг 3) и `Settings()` конструктором без аргументов; все последующие задачи принимают `settings: Settings` первым аргументом.

- [ ] **Step 1: Добавить зависимости через poetry**

Из каталога `s3-gateway/`:

```bash
poetry add uvicorn boto3 redis python-multipart
poetry add --group dev pytest moto
```

В `pyproject.toml` добавить секцию (версии не фиксировать вручную):

```toml
[tool.pytest.ini_options]
pythonpath = ["src"]
testpaths = ["tests"]
```

Затем `poetry install`.

- [ ] **Step 2: Написать падающий тест `tests/test_settings.py`**

```python
import json
from pathlib import Path

from settings import Settings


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
```

Важно: JSON-источник поддерживает вложенность `{"s3": {"bucket": ...}}` → поле `s3_bucket` (префикс секции `s3_` = имя поля; раскрывать вложенность в `_`-имена полей перед валидатором).

- [ ] **Step 3: Реализовать `src/settings.py`**

Класс `Settings(BaseSettings)`:

- `model_config = SettingsConfigDict(env_prefix="S3GW_", extra="ignore")`
- Переопределить `settings_customise_sources`: `(init_settings, env_settings, JsonConfigSource)` — JSON ниже env по приоритету. `JsonConfigSource` — собственный `PydanticBaseSettingsSource`, читающий файл из поля окружения `S3GW_CONFIG_FILE` (дефолт `config.json`); если файла нет — пустой dict; вложенные словари раскрываются в `_`-имена полей.
- Поля (имя → тип → дефолт):
  - `s3_endpoint_url: str = ""`, `s3_bucket: str = "clearml"`, `s3_access_key: str = ""`, `s3_secret_key: str = ""`, `s3_region: str = "us-east-1"`, `s3_path_style: bool = True`, `s3_ensure_bucket: bool = True`
  - `host: str = "0.0.0.0"`, `port: int = 8081`
  - `max_upload_size_mb: int = 0` (0 = без лимита), `cache_timeout_sec: int = 300`, `disable_browser_caching: bool = False`
  - `auth_enabled: bool = True`, `auth_cookie_names: list[str] = ["clearml_token_basic"]`, `auth_tokens_cache_threshold_sec: int = 43200`, `api_server_host: str = "http://apiserver:8008"`, `service_user_key: str = ""`, `service_secret_key: str = ""`
  - `redis_host: str = "redis"`, `redis_port: int = 6379`, `redis_password: str | None = None`
  - `cors_origins: str = "*"`

- [ ] **Step 4: Создать `config.json` (дефолты без секретов) и заглушку `src/app.py`**

`config.json` — все не-секретные дефолты в вложенной форме (`{"s3": {...}, "server": {...}, ...}` по префиксам полей; секреты не включать). `src/app.py` — пока только `def build_app() -> None: ...` (заполняется в Task 7) и `if __name__ == "__main__": raise SystemExit("not implemented yet")`.

- [ ] **Step 5: Прогнать тесты**

Run: `cd s3-gateway && poetry run pytest tests/test_settings.py -v`
Expected: 4 PASS.

- [ ] **Step 6: Commit**

```bash
git add s3-gateway/pyproject.toml s3-gateway/poetry.lock s3-gateway/config.json s3-gateway/src s3-gateway/tests
git commit -m "feat(s3-gateway): каркас проекта и настройки pydantic-settings"
```

---

### Task 2: Слой хранилища S3Store

**Files:**
- Create: `s3-gateway/src/s3store.py`
- Test: `s3-gateway/tests/test_s3store.py`

**Interfaces:**
- Consumes: `settings.Settings` (Task 1)
- Produces: `src/s3store.py::S3Store`:
  - `S3Store(settings: Settings)` — внутри `boto3.client("s3", endpoint_url=settings.s3_endpoint_url, aws_access_key_id=..., aws_secret_access_key=..., region_name=..., config=Config(s3={"addressing_style": "path" if settings.s3_path_style else "auto"}))`
  - `ensure_bucket(self) -> None` — создать бакет, если его нет (игнорировать BucketAlreadyOwnedByYou/BucketAlreadyExists)
  - `put(self, key: str, fileobj) -> None` — `upload_fileobj(fileobj, Bucket, Key)` (стриминг, автоматический multipart для больших файлов)
  - `head(self, key: str) -> dict | None` — `{"content_length": int, "content_type": str|None, "last_modified": datetime}` либо `None` (404/NoSuchKey)
  - `get(self, key: str, byte_range: str | None = None) -> tuple[StreamingBody, dict]` — `(body, headers)`, где headers содержит `Content-Length` и, если был Range, `Content-Range`; при `InvalidRange` поднимает `botocore.exceptions.ClientError`
  - `delete(self, key: str) -> None`
  - `list_prefix(self, prefix: str) -> list[str]` — все ключи под префиксом `prefix` (пагинация через ContinuationToken)
  - `delete_keys(self, keys: list[str]) -> int` — батчами по 1000 через `delete_objects`, возвращает число удалённых

- [ ] **Step 1: Написать падающий тест `tests/test_s3store.py`**

```python
import pytest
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
    assert body.read() == b"234"
    assert headers["Content-Range"] == "bytes 2-5/10"


def test_unsatisfiable_range_raises(store):
    store.ensure_bucket()
    store.put("r.bin", io.BytesIO(b"123"))
    with pytest.raises(ClientError):
        store.get("r.bin", byte_range="bytes=100-200")


def test_list_and_delete_prefix(store):
    store.ensure_bucket()
    for k in ("d/1.txt", "d/sub/2.txt", "other/3.txt"):
        store.put(k, io.BytesIO(b"x"))
    keys = store.list_prefix("d/")
    assert sorted(keys) == ["d/1.txt", "d/sub/2.txt"]
    assert store.delete_keys(keys) == 2
    assert store.head("d/1.txt") is None
    assert store.head("other/3.txt") is not None
```

(импорты `io`, `botocore.exceptions.ClientError` — в начале файла)

- [ ] **Step 2: Прогнать тест — убедиться, что падают**

Run: `cd s3-gateway && poetry run pytest tests/test_s3store.py -v`
Expected: FAIL (`ModuleNotFoundError: s3store`).

- [ ] **Step 3: Реализовать `src/s3store.py`**

Класс `S3Store` с методами из блока Interfaces. `head` ловит `ClientError` с кодами `404`/`NoSuchKey`. `get` при `byte_range` передаёт `Range=byte_range` в `get_object`. `list_prefix` — цикл `list_objects_v2` с `Prefix=prefix`, сбор `Contents[].Key`, пагинация по `IsTruncated`/`NextContinuationToken`.

- [ ] **Step 4: Прогнать тесты — все проходят**

Run: `poetry run pytest tests/test_s3store.py -v`
Expected: 5 PASS.

- [ ] **Step 5: Commit**

```bash
git add s3-gateway/src/s3store.py s3-gateway/tests/test_s3store.py
git commit -m "feat(s3-gateway): слой хранилища S3Store поверх boto3"
```

---

### Task 3: Эндпоинт загрузки `POST /`

**Files:**
- Create: `s3-gateway/src/routes.py`
- Modify: `s3-gateway/src/app.py` (создание FastAPI-приложения с роутером)
- Test: `s3-gateway/tests/test_upload.py`

**Interfaces:**
- Consumes: `Settings` (Task 1), `S3Store` (Task 2)
- Produces: `src/routes.py::create_app(settings: Settings, store: S3Store, auth: "AuthHandler | None" = None) -> FastAPI` — фабрика приложения; в Task 6 к ней добавляется зависимость авторизации, в Task 7 — сборка в `app.py`. `AuthHandler` пока не существует — типизируем как `object | None`-заглушку через `TYPE_CHECKING`, импортировать не надо.

- [ ] **Step 1: Написать падающий тест `tests/test_upload.py`**

```python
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
    with mock_aws():
        s = Settings(_env_file=None)
        st = S3Store(s)
        st.ensure_bucket()
        c = TestClient(create_app(s, st))
        r = c.post("/", files={"big.bin": io.BytesIO(b"x" * (2 * 1024 * 1024))})
    assert r.status_code == 413
```

- [ ] **Step 2: Прогнать тест — убедиться, что падает**

Run: `poetry run pytest tests/test_upload.py -v`
Expected: FAIL (`ModuleNotFoundError: routes`).

- [ ] **Step 3: Реализовать `src/routes.py` (первая версия) и собрать приложение**

`create_app(settings, store, auth=None) -> FastAPI`:
- Подключить `CORSMiddleware` с `allow_origins=settings.cors_origins.split(",")` (дефолт `*` — как в конфиге image).
- Middleware (до обработчиков): если `request.headers.get("content-encoding")` — вернуть 415 с текстом `Content encoding is not supported (<enc>)` (как в оригинале).
- Если `settings.max_upload_size_mb > 0`: при `Content-Length > max_upload_size_mb * 1024 * 1024` — 413.
- `POST /`: получить `await request.form()` (нужен `python-multipart`); для каждого элемента `multi_items()`:
  - ключ = имя поля; нормализация: `lstrip("/")`; если после нормализации путь содержит компонент `..` или пуст — пропустить поле (в оригинале `safe_join` → NotFound; ведём себя как 404 на весь запрос, как в оригинале: `raise NotFound`);
  - записать через `store.put(key, fileobj.file)` (стриминг из `UploadFile`);
  - собрать список успешных ключей;
  - ответ: `JSONResponse(json.dumps(keys), status_code=200)` — ровно как оригинал (список путей строкой JSON).
- `GET /` (ping): вернуть `"OK", 200` (авторизация будет добавлена в Task 6).
- Ответ upload при ошибке валидации пути — 404 (как NotFound в оригинале).

В `src/app.py`: `build_app()` возвращает `create_app(Settings(), store, auth)`; `if __name__ == "__main__"` — `uvicorn.run(app, host=settings.host, port=settings.port)` + `store.ensure_bucket()` при `settings.s3_ensure_bucket`.

- [ ] **Step 4: Прогнать тесты**

Run: `poetry run pytest tests/test_upload.py -v`
Expected: 8 PASS.

- [ ] **Step 5: Commit**

```bash
git add s3-gateway/src s3-gateway/tests
git commit -m "feat(s3-gateway): эндпоинт multipart-загрузки POST /"
```

---

### Task 4: Эндпоинт скачивания `GET /<path>`

**Files:**
- Modify: `s3-gateway/src/routes.py`
- Test: `s3-gateway/tests/test_download.py`

**Interfaces:**
- Consumes: `S3Store.get(key, byte_range)`, `S3Store.head(key)` (Task 2), `create_app` (Task 3)
- Produces: маршрут `GET /{path:path}` внутри `create_app`; заголовки ответа: `Content-Length`, `Cache-Control: public, max-age=<cache_timeout_sec>`, при `?download` — `Content-Disposition: attachment; filename="<basename>"`, при Range — `206` + `Content-Range` + `Content-Length` длины диапазона.

- [ ] **Step 1: Написать падающий тест `tests/test_download.py`**

```python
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
    assert r.content == b"234"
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
```

- [ ] **Step 2: Прогнать тест — убедиться, что падает**

Run: `poetry run pytest tests/test_download.py -v`
Expected: FAIL (404 на всё / 405).

- [ ] **Step 3: Реализовать `GET /{path:path}` в `routes.py`**

Логика (по оригиналу `download()`):
- Нормализация пути как в Task 3 (traversal → 404).
- `head = store.head(path)`; если `None` → 404.
- Парсинг заголовка `Range`: только формат `bytes=start-end` / `bytes=start-` / `bytes=-suffix` (suffix支持 — для Review Focus №2; при парсе невозможно → игнорировать Range, вернуть 200 целиком). Сформировать строку для S3 `bytes=start-end`.
- `body, headers = store.get(path, byte_range=...)`; `ClientError` с `InvalidRange` → 416.
- Мimetype: `mimetypes.guess_type(basename)`; если тип из gzip-энкодинга — `application/octet-stream`, иначе отдать как есть (оригинал: `mimetype=None` при encoding, иначе guess — повторить ветвление оригинала).
- Заголовки: `Content-Length`; `Cache-Control: public, max-age=<settings.cache_timeout_sec>`; при `settings.disable_browser_caching` — добавить `Pragma: no-cache`, `Cache-Control: no-cache`, `Expires: 0` (как в оригинале); при query-параметре `download` — `Content-Disposition: attachment`.
- При Range — статус 206 и `Content-Range` из `store.get`.
- Ответ стримить: `StreamingResponse(body, status_code=..., headers=..., media_type=...)`.

- [ ] **Step 4: Прогнать тесты**

Run: `poetry run pytest tests/test_download.py -v`
Expected: 7 PASS.

- [ ] **Step 5: Commit**

```bash
git add s3-gateway/src s3-gateway/tests
git commit -m "feat(s3-gateway): эндпоинт скачивания GET /<path> с Range"
```

---

### Task 5: Эндпоинты `DELETE /<path>` и `POST /delete_many`

**Files:**
- Modify: `s3-gateway/src/routes.py`
- Test: `s3-gateway/tests/test_delete.py`

**Interfaces:**
- Consumes: `S3Store.delete/head/list_prefix/delete_keys` (Task 2)
- Produces: `DELETE /{path:path}` → 200 с JSON-строкой пути либо 404 с текстом `File <path> not found`; `POST /delete_many` (JSON `{"files": [...]}`) → 200 `{"deleted": {path: "path"}, "errors": {path: "reason"}}` (формат ровно как в `batch_delete()` оригинала).

- [ ] **Step 1: Написать падающий тест `tests/test_delete.py`**

```python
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
```

- [ ] **Step 2: Прогнать тест — убедиться, что падает**

Run: `poetry run pytest tests/test_delete.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать оба эндпоинта в `routes.py`**

`DELETE /{path:path}`: нормализация (traversal → 404); `head` → если `None`: 404 с текстом `File <path> not found` (оригинал отдаёт текст через `abort(Response(...))`); иначе `store.delete(path)`, ответ `JSONResponse(json.dumps(path))`.

`POST /delete_many`: тело — JSON `{"files": [...]}`; для каждого пути (сначала `urllib.parse.unquote_plus`, как в оригинале):
- пустой/после-strip-пустой или traversal → `errors[path] = "Empty path not allowed"` / `"Not found"` для traversal (traversal не удалять ничего!);
- `head(path)` есть → `delete` → `deleted[path] = path`;
- иначе `list_prefix(path + "/")` непусто → `delete_keys(keys)` → `deleted[path] = path`;
- иначе `errors[path] = "Not found"`.
Ответ: `{"deleted": ..., "errors": ...}` — 200 всегда (как в оригинале).

- [ ] **Step 4: Прогнать все тесты шлюза**

Run: `poetry run pytest -v`
Expected: все PASS (Task 1–5).

- [ ] **Step 5: Commit**

```bash
git add s3-gateway/src s3-gateway/tests
git commit -m "feat(s3-gateway): DELETE /<path> и POST /delete_many"
```

---

### Task 6: Авторизация (эмуляция `auth.py`)

**Files:**
- Create: `s3-gateway/src/auth.py`
- Modify: `s3-gateway/src/routes.py` (подключение проверки)
- Test: `s3-gateway/tests/test_auth.py`

**Interfaces:**
- Consumes: `Settings` (auth_enabled, auth_cookie_names, auth_tokens_cache_threshold_sec, api_server_host, service_user_key, service_secret_key, redis_host/port/password)
- Produces: `src/auth.py::AuthHandler(settings: Settings, redis_client)`:
  - `get_token(request) -> str | None` — `Authorization: Bearer <token>`; не-Bearer заголовок → 401 (abort); иначе куки из `settings.auth_cookie_names`; иначе `None`
  - `validate(request) -> None` — нет токена → 401; иначе `_validate_and_get_token_info(token)`
  - `_validate_and_get_token_info(token: str) -> TokenInfo` — redis `GET token_<sha256(token)>` (если токен длиннее 256 — хешировать, иначе как есть, как в оригинале); при промахе — вызов apiserver `Session(service="auth").send_request(action="validate_token", json={"token": token})` под кредами `service_user_key/service_secret_key` и хостом `api_server_host`; невалидный → 401; 500 от apiserver → 500; успех → `setex(token_<hash>, auth_tokens_cache_threshold_sec, json)`; Session создаётся лениво один раз через метод `_make_session()` (выделен ради мокирования в тестах).
  - `TokenInfo` — dataclass(company: str, user: str | None).
- В `create_app`: если `settings.auth_enabled` — создать `AuthHandler` и вешать `validate` на все маршруты; `GET /` (ping) валидирует только если токен-present (поведение оригинала `ping()`).

- [ ] **Step 1: Написать падающий тест `tests/test_auth.py`**

Полный файл (фикстура `auth_client` готовит settings с `auth_enabled=true`, mock S3, фейковый redis с预先 залоченным токеном `good-token` и фейковую Session; у коротких токенов ключ redis — `token_<token>` без хеширования, как в оригинале):

```python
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
               cookies={"clearml_token_basic": "good-token"})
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
```

- [ ] **Step 2: Прогнать тест — убедиться, что падает**

Run: `poetry run pytest tests/test_auth.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать `src/auth.py` и подключить в `routes.py`**

Портировать логику `fileserver/auth.py` один-в-один (см. `/tmp/clearml-server-src/fileserver/auth.py`): `get_token`, `validate`, `_validate_and_get_token_info`, кэш redis `token_<sha256|token>`, `FileserverSession` на `clearml_agent.backend_api.Session` с `client = "fileserver"`. Redis-клиент: `redis.StrictRedis(host=settings.redis_host, port=settings.redis_port, password=settings.redis_password)`. В `create_app` — зависимость FastAPI, вызывающая `auth.validate(request)` для upload/download/delete; ping — условная проверка. Ошибки: `abort`-эквиваленты — HTTPException с тем же текстом/кодом.

- [ ] **Step 4: Прогнать все тесты**

Run: `poetry run pytest -v`
Expected: все PASS.

- [ ] **Step 5: Commit**

```bash
git add s3-gateway/src s3-gateway/tests
git commit -m "feat(s3-gateway): эмуляция авторизации fileserver (Bearer/cookie + redis-кэш)"
```

---

### Task 7: Сборка приложения, Dockerfile, smoke-тест образа

**Files:**
- Modify: `s3-gateway/src/app.py` (полная сборка)
- Modify: `s3-gateway/Dockerfile` (удалить `COPY registry_config.json .`)
- Create: `s3-gateway/.dockerignore`
- Test: smoke-прогон docker-образа

**Interfaces:**
- Consumes: всё из Task 1–6
- Produces: docker-образ `clearml-s3-gateway`, запускаемый `python app.py`; контейнер стартует при `S3GW_S3_ENSURE_BUCKET=false` без доступного S3 и отвечает `OK` на `GET /`.

- [ ] **Step 1: Довести `src/app.py`**

```python
def build_app() -> tuple[FastAPI, Settings]:
    settings = Settings()
    store = S3Store(settings)
    if settings.s3_ensure_bucket:
        store.ensure_bucket()
    auth = AuthHandler(settings, redis.StrictRedis(
        host=settings.redis_host, port=settings.redis_port,
        password=settings.redis_password)) if settings.auth_enabled else None
    return create_app(settings, store, auth), settings


if __name__ == "__main__":
    app, settings = build_app()
    uvicorn.run(app, host=settings.host, port=settings.port)
```

- [ ] **Step 2: Адаптировать Dockerfile и добавить `.dockerignore`**

В `Dockerfile` удалить строку `COPY registry_config.json .` (файла нет в проекте; назначение неизвестно — решение зафиксировано в дизайне). Остальное не менять. `.dockerignore`: `.venv`, `tests`, `__pycache__`, `*.pyc`, `.pytest_cache`.

- [ ] **Step 3: Собрать образ**

Run: `docker build -t clearml-s3-gateway s3-gateway/`
Expected: build успешно (без `registry_config.json`).

- [ ] **Step 4: Smoke-тест контейнера**

```bash
docker run -d --name s3gw-smoke -p 127.0.0.1:18081:8081 \
  -e S3GW_S3_ENSURE_BUCKET=false -e S3GW_AUTH_ENABLED=false clearml-s3-gateway
sleep 2 && curl -sf http://127.0.0.1:18081/ && docker rm -f s3gw-smoke
```

Expected: `OK`.

- [ ] **Step 5: Commit**

```bash
git add s3-gateway/src/app.py s3-gateway/Dockerfile s3-gateway/.dockerignore
git commit -m "feat(s3-gateway): сборка приложения и docker-образ"
```

---

### Task 8: Интеграционная проверка на реальном RustFS (требование владельца)

**Files:**
- Create: `s3-gateway/compose.integration.yaml`
- Create: `s3-gateway/scripts/integration-test.sh`
- Test: полный прогон скрипта (docker на машине владельца)

**Interfaces:**
- Consumes: всё из Task 1–7 (образ `clearml-s3-gateway`, собранный в Task 7)
- Produces: воспроизводимая интеграционная проверка — bash-скрипт с nonzero-кодом при любом провале; используется перед финальным ревью ветки

**Контекст для исполнителя:** реальный RustFS крутится контейнером (референс env/образа — `~/lanit_projects/landev/local_dudes_infra/minio.compose.yaml` и `rustfs.env`: там заданы имена env-переменных RustFS для ключей/секрета и тома). В интеграционных тестах проверяется только redis-ветка авторизации (токен pré-seed'ится в redis напрямую) — путь `validate_token` через apiserver требует полного стека ClearML и покрыт юнит-тестами Task 6.

- [ ] **Step 1: `compose.integration.yaml`**

Сервисы (все в одной docker-сети):
- `rustfs`: образ `rustfs/rustfs:latest`, env из референса (access key `test`, secret `test12345` или как в референсе — зафиксировать в файле), именованный том для /data, без публикации портов наружу.
- `redis`: `redis:7-alpine`.
- `s3-gateway`: build из `.`, env: `S3GW_S3_ENDPOINT_URL=http://rustfs:9000`, `S3GW_S3_BUCKET=clearml-it`, `S3GW_S3_ACCESS_KEY`/`S3GW_S3_SECRET_KEY` = creds rustfs, `S3GW_S3_ENSURE_BUCKET=true`, `S3GW_AUTH_ENABLED=true`, `S3GW_REDIS_HOST=redis`, `S3GW_API_SERVER_HOST=http://localhost:1` (не используется при cache-hit); порт `127.0.0.1:18081:8081`; `depends_on: rustfs, redis`; `restart: unless-stopped`.

- [ ] **Step 2: `scripts/integration-test.sh`**

Скрипт (bash, `set -euo pipefail`, trap cleanup `docker compose -f compose.integration.yaml down -v`):
1. `docker compose up -d --build` (из каталога s3-gateway);
2. ждать `GET /127.0.0.1:18081/` == `OK` (до 60 сек);
3. `docker compose exec -T redis redis-cli SET token_integration-token '{"company": "default", "user": "u"}'`;
4. проверки curl (каждая — явный expect, при расхождении — fail с именем проверки):
   - `GET /` без токена → 200 `OK` (ping не требует токена);
   - `GET /missing` без токена → 401 (auth включён);
   - `POST /` с `Authorization: Bearer integration-token`, два поля (`a/1.txt`=hello, `b/2.txt`=world) → 200, тело — JSON-массив путей;
   - `POST /` без токена → 401;
   - `POST /` с `Content-Encoding: gzip` → 415;
   - `POST /` с полями `ok.txt` и `../evil.txt` → 404 и `ok.txt` НЕ сохранён (последующий `GET /ok.txt` → 404);
   - `GET /a/1.txt` с токеном → `hello`, заголовок `Cache-Control: public, max-age=300`;
   - `GET /a/1.txt` с `Range: bytes=0-3` → 206, тело `hell`, `Content-Range: bytes 0-3/5`;
   - `GET /a/1.txt?download` с токеном → `Content-Disposition: attachment`;
   - `DELETE /a/1.txt` с токеном → 200; `GET /a/1.txt` → 404;
   - `POST /delete_many` с токеном, `{"files": ["b/2.txt", "missing"]}` → 200, `deleted` содержит `b/2.txt`, `errors` содержит `missing`;
   - префикс: загрузить `p/sub/1.txt`, `POST /delete_many` `{"files": ["p"]}` → 200, `deleted` содержит `p`, subsequent `GET /p/sub/1.txt` → 404.
5. Итог: `ALL CHECKS PASSED`, exit 0.

- [ ] **Step 3: Прогон**

Run: `cd s3-gateway && docker compose -f compose.integration.yaml up -d --build && bash scripts/integration-test.sh`
Expected: `ALL CHECKS PASSED`; при провале — имя проверки и расхождение.

- [ ] **Step 4: Commit**

```bash
git add s3-gateway/compose.integration.yaml s3-gateway/scripts/integration-test.sh
git commit -m "test(s3-gateway): интеграционная проверка на реальном RustFS"
```
