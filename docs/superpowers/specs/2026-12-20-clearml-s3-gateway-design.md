# Дизайн: S3-шлюз вместо fileserver в ClearML (фаза 1)

Дата: 2026-12-20
Статус: согласован с владельцем (подход «шлюз» выбран в диалоге 2026-12-20)

## Наведение и зачем

Деплой ClearML (OSS `clearml/server:2.4.0`, docker compose) хранит артефакты в
bind-монтировании `./clearml/data/fileserver`. В OSS-версии ClearML нет
нативной поддержки S3 как хранилища fileserver (проверено по исходникам
`clearml/clearml-server`: S3-бэкенда fileserver не существовало ни в одной
версии; presign в OSS apiserver отсутствует; это фича Enterprise).

Цель владельца: уйти от fileserver и хранить всё на S3 (RustFS).

Единственный способ сохранить 100% функциональности (загрузки SDK, UI-превью,
`async_urls_delete`, авторизация по токенам) — небольшой сервис-шлюз,
эмулирующий HTTP API fileserver поверх S3. Данные лежат нативными
S3-объектами в RustFS, поэтому внешние инструменты (mc/rclone, lifecycle,
репликация) работают как обычно, а будущий переход на нативную S3-поддержку
(если появится) тривиален.

## Цели

- Сервис `s3-gateway`, совместимый с API fileserver `clearml/server:2.4.0`
  (эндпоинты, коды ответов, заголовки, авторизация).
- Хранение объектов в S3-совместимом бакете RustFS (boto3, path-style).
- Конфигурация через pydantic-settings (env + опциональный JSON-файл).
- Зависимости — через poetry ( окружение уже подготовлено владельцем).
- Замена контейнера fileserver в docker compose без изменений в apiserver,
  webserver, async_delete (имя сервиса/alias в сети сохраняется).

## Не-цели (этап 1)

- HAProxy/lego и TLS (фаза 3; решения по доменам зафиксированы в разделе «Фаза 3» ниже, 2026-12-20).
- Именованные тома для всех сервисов стека (фаза 2).
- Миграция существующих артефактов из `./clearml/data/fileserver` в бакет
  (отдельная задача; структура ключей шлюза совпадает со структурой
  `/mnt/fileserver`, поэтому миграция = копирование дерева в корень бакета).
- Аутентификация/авторизация сверх эмуляции существующей.

## Анти-цели

- Не изобретать S3-протокол: шлюз говорит на HTTP API fileserver, а не на S3.
- Не эмулировать то, чего fileserver не имеет (list objects, versioning и т.п.).

## Ограничения и факты из исходников

API fileserver (`fileserver/fileserver.py`, `fileserver/auth.py`,
`fileserver/config/default/fileserver.conf`):

| Эндпоинт | Поведение |
|---|---|
| `GET /` | ping → `OK`, 200 |
| `POST /` | multipart/form-data; имя поля = путь файла (relative); запись под `/mnt/fileserver`; ответ — JSON-список путей, 200 |
| `GET /<path>` | отдача файла; `?download` → Content-Disposition; mimetype по расширению (gzip → octet-stream); cache-control по `cache_timeout_sec` (300) |
| `DELETE /<path>` | удаление файла; 404, если нет |
| `POST /delete_many` | JSON `{"files": [...]}`; файлы удаляются, «каталоги» — рекурсивно; ответ `{"deleted": {...}, "errors": {...}}` |

Прочее:
- 415, если у запроса есть `Content-Encoding` (сжатое тело не принимается).
- CORS: origins `*` (дефолт конфига image).
- **Авторизация включена по умолчанию** (`fileserver.auth.enabled: true`):
  каждый запрос (кроме ничего) валидируется по `Authorization: Bearer <token>`
  или куке `clearml_token_basic`; токен проверяется через apiserver
  (`auth.validate_token`) с кэшем в redis (`token_<sha256>`, TTL 12ч);
  сессия apiserver ходит под сервисными кредами fileserver
  (`secure.credentials.fileserver.user_key/user_secret`).
- Лимит размера загрузки `max_upload_size_mb` (дефолт 0 = без лимита).
- `Range`-запросы: оригинал отдаёт их через `send_from_directory` — шлюз
  обязан поддерживать Range (resume-загрузки SDK).

## Подходы (рассматривались)

1. **Клиентский S3** (`output_uri`/`files_server: s3://` в clearml.conf):
   отброшен — ломает UI (нет presign в OSS), не убирает fileserver,
   «всё на S3» не достигается.
2. **FUSE-монтирование бакета** (s3fs/rclone/JuiceFS) под оригинальный
   fileserver: отброшен — противоречит «увести fileserver», типичные болячки
   FUSE+S3 (атомарность, metadata, размонтирования).
3. **Свой шлюз, эмулирующий API fileserver поверх S3** — выбран владельцем.
   Готовых аналогов не существует ( ресёрч 2026-12-20: ни проектов, ни PR в
   апстрим; generic S3-шлюзы работают в обратную сторону).

## Дизайн

### Компонент

`python` сервис FastAPI + uvicorn в каталоге `s3-gateway/` (уже создан
владельцем: Dockerfile-пример, pyproject.toml, poetry.lock, .venv).

Структура (Dockerfile копирует `src/` в `/opt/app`, запуск `python app.py`):

```
s3-gateway/
├── Dockerfile            (адаптируется под реальную структуру)
├── pyproject.toml        (дополнить: uvicorn, boto3, redis, python-multipart; dev: pytest, moto)
├── config.json           (дефолты настроек, если присутствует)
├── src/
│   ├── app.py            (точка входа: uvicorn.run)
│   ├── settings.py       (pydantic-settings: env + optional JSON)
│   ├── s3.py             (boto3-клиент, path-style, ensure bucket)
│   ├── auth.py           (эмуляция auth.py: Bearer/cookie → redis-кэш → apiserver)
│   └── routes.py         (эндпоинты fileserver API)
└── tests/
```

### Эмуляция API → S3

- `POST /`: каждое поле multipart → `put_object` (стриминг; для больших
  файлов boto3 сам делает chunked multipart через `upload_fileobj`).
  Имя поля = ключ объекта (нормализация: `lstrip("/")`).
- `GET /<path>`: `get_object` со стримингом; поддержка заголовка `Range`
  (прокидываем в `Range=` параметра get_object; 206 + Content-Range);
  `?download` → `Content-Disposition: attachment`; mimetypes как в оригинале;
  `Cache-Control: max-age=300` (настраиваемо); 404 если объекта нет.
- `DELETE /<path>`: `delete_object` (идемпотентно: S3 не ругается на
  отсутствие; но как в оригинале — 404, если head_object не нашёл).
- `POST /delete_many`: по каждому пути — `delete_object`; если не найден как
  файл — считать префиксом: `list_objects_v2` + батчи `delete_objects`
  (аналог rmtree); ответ `{"deleted": {...}, "errors": {...}}` (пустые пути →
  errors, как в оригинале).
- 415 при наличии `Content-Encoding`; CORS `*` (настраиваемо).
- `GET /` → `OK` + healthcheck для compose.

### Авторизация

Порт логики `auth.py` один-в-оно:
- `enabled` (дефолт true, как в image), `cookie_names` (дефолт
  `["clearml_token_basic"]`), `tokens_cache_threshold_sec` (дефолт 43200).
- Токен: `Authorization: Bearer ...` или кука; не-Bearer → 401.
- Валидация: redis `GET token_<sha256(token)>` → при промахе вызов apiserver
  `auth.validate_token` через `clearml_agent.backend_api.Session` под
  сервисными кредами fileserver (именно поэтому `clearml` уже в
  dependencies — переиспользуем подписание запросов, не реализуем его сами);
  результат кэшируем в redis с тем же TTL.
- Redis: host/port/password из env (в compose — сервис `redis`).

### Конфигурация (pydantic-settings)

Класс `Settings(BaseSettings)`, sources (по приоритету): env (префикс
`S3GW_`) → `config.json` (если существует) → дефолты.

Поля:
- S3: `endpoint_url` (напр. `http://rustfs:9000`), `bucket`, `access_key`,
  `secret_key`, `region` (дефолт `us-east-1`), `path_style=true`,
  `ensure_bucket=true` (создать бакет при старте, если нет).
- Server: `host=0.0.0.0`, `port=8081` (совпадает с fileserver).
- Upload: `max_upload_size_mb=0` (0 = без лимита).
- Download: `cache_timeout_sec=300`, `disable_browser_caching=false`.
- Auth: как выше + `api_server_host` (`http://apiserver:8008`),
  `service_user_key`, `service_secret_key` (креды fileserver-сервиса).
- Redis: `redis_host`, `redis_port`, `redis_password`.
- CORS: `cors_origins="*"`.

Секреты (access/secret key, service keys) — только из env, в config.json
не дублируем.

### Dockerfile

База — пример владельца (multi-stage, python:3.14-slim-bookworm, poetry
2.5.1, in-project venv). Адаптация:
- `COPY src ./` — код из `s3-gateway/src/`;
- `COPY config.json .` — остаётся (создаём с дефолтами, без секретов);
- `COPY registry_config.json .` — **решение**: файл не найден в проекте и
  его назначение неизвестно; удаляем строку из Dockerfile (владелец вернёт,
  если он ему нужен);
- healthcheck не добавляем (compose-уровень);
- non-root запуск не добавляем (как в примере; отметить как возможное
  улучшение).

### Интеграция в docker compose (фаза 2, контур здесь)

- Сервис `s3-gateway` (build `./s3-gateway`), сеть `backend`,
  **network alias `fileserver`** — чтобы `NGINX_FILESERVER_ADDRESS`,
  `--fileserver-host http://fileserver:8081` и `depends_on` не менялись.
- Контейнер `fileserver` (clearml/server) удаляется; у apiserver пропадает
  том `/mnt/fileserver`.
- Env шлюза: `S3GW_S3_ENDPOINT_URL=http://rustfs:9000`, `S3GW_REDIS_HOST=redis`,
  `S3GW_API_SERVER_HOST=http://apiserver:8008`, креды — из `.env`.
- RustFS (`rustfs/rustfs:latest`, named volume `rustfs_data:/data`) добавляется
  в тот же compose в фазе 2 (референс настройки —
  `~/lanit_projects/landev/local_dudes_infra/minio.compose.yaml`; скрипты
  создания бакетов НЕ переносим — бакет создаёт шлюз при старте).

### Тестирование

- pytest + moto (mock S3) + fastapi TestClient: все эндпоинты, коды,
  Range, delete_many (файлы/префиксы/пустые пути), 415, auth (mock redis +
  monkeypatch Session).
- Ручная проверка в compose — фаза 2.

## Что осталось исполнителю (builder)

- Точная нормализация имён полей multipart (safe_join-эквивалент: защита от
  `../` — обязательно, в оригинале safe_join отбрасывает escape).
- Формат заголовков/кодов точьте по поведению TestClient против оригинала.
- Имя poetry-пакета/модулей — на усмотрение (pyproject уже задан владельцем).

## Фаза 3: HAProxy + lego — зафиксированные решения владельца (2026-12-20)

Домены и схема публикации:

| Домен | Назначение | Бэкенд |
|---|---|---|
| `clearml.lenowmain.ru` | единая точка входа: UI + `/api` + `/files` | webserver:80 (его nginx проксирует `/api` → apiserver, `/files` → шлюз) |
| `s3-web.clearml.lenowmain.ru` | консоль RustFS (админка) | rustfs:9001 |
| `lb.clearml.lenowmain.ru` | **stats-страница HAProxy** (`stats enable` + stats-socket, под basic-auth) — отдельной «менеджмент-консоли» у HAProxy нет, это stats | internal stats-socket haproxy |

Решения:
- **mongo-express — без домена**: только SSH-туннель (`ssh -L 8082:localhost:8082 <host>`), наружу не публикуется.
- **Домен `s3.<...>` для S3 API RustFS НЕ делается**: в gateway-архитектуре прямой доступ к RustFS никому не нужен (все файлы через шлюз); RustFS остаётся во внутренней docker-сети. Вернуться к идее можно при клиентском S3-режиме (output_uri) или presigned-ссылках.
- **Сертификат: wildcard `*.clearml.lenowmain.ru`**, lego DNS-01 через Regru (как в референсе remna-cluster). Один сертификат покрывает все текущие/будущие поддомены; добавление домена в будущем = только DNS-запись.
- DNS-01 не требует, чтобы домен указывал на хост (сертификат выпустится и за NAT); достижимость хоста по домену для клиентов — на стороне сети владельца.
- Env-заменители в фазе 2: `WEBSERVER__apiBaseUrl=https://clearml.lenowmain.ru/api`, `WEBSERVER__filesBaseUrl=https://clearml.lenowmain.ru/files`, `CLEARML_FILES_HOST=https://clearml.lenowmain.ru/files` (захардкоженные `http://10.55.121.15:8443` в docker-compose.yaml удалить).
- HAProxy: host-публикация только 80/443; port 8443 у webserver убирается. Конфиг haproxy/lego — ro-бинды (редактируемый конфиг, не данные); certs/lego-data — именованные тома (требование владельца «без биндов» распространяется на данные).
- Референс реализации: `~/actual_project/remna-cluster/haproxy` (run-lego.sh, deploy-haproxy.sh, bootstrap-selfsigned.sh, ofelia 12ч). Креды Regru — только через .env (старые из lego.env.expl ротировать).

## Открытые вопросы владельца

- Миграция существующих артефактов (фаза 2): перенос из `./clearml/data/fileserver` в бакет (rclone/mc mirror) или старт начисто.