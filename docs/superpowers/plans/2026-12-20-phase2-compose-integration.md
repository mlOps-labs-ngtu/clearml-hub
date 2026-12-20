# Фаза 2: Интеграция s3-gateway + RustFS + именованные тома в docker compose — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Заменить контейнер fileserver на s3-gateway с хранением в RustFS, перевести все данные стека на именованные тома, параметризовать URL — без поломки текущего доступа (до фазы 3).

**Architecture:** В основном `docker-compose.yaml` сервис `fileserver` (clearml/server) заменяется сервисом `s3-gateway` (build ./s3-gateway) с network alias `fileserver` в сети `backend` — чтобы `NGINX_FILESERVER_ADDRESS` и `--fileserver-host http://fileserver:8081` не менялись. Рядом поднимается `rustfs` (именованный том, без портов наружу). Bind-монтирования данных заменяются именованными томами; конфиги-редактируемые файлы (nginx template, agent conf) и системные пути (docker.sock, /opt/clearml/agent) остаются биндами.

**Tech Stack:** docker compose (v2), образы clearml/server:2.4.0, rustfs/rustfs:latest, redis:8.8.6, mongo:8.3.18, elasticsearch:8.19.26; bash для smoke-скрипта.

**Spec:** `docs/superpowers/specs/2026-12-20-clearml-s3-gateway-design.md` (разделы «Интеграция в docker compose», «Именованные тома», «Фаза 3 — зафиксированные решения»)

## Global Constraints

- Код `s3-gateway/` НЕ менять (фаза 1 завершена, ветка stacked: `feature/compose-integration` от `feature/s3-gateway`).
- HAProxy/lego НЕ делать (фаза 3). Домены в этот план не вводятся как рабочие значения.
- `gpu-agent.docker-compose.yaml` НЕ менять (всё env-дривенное).
- mongo-express публикуется только на `127.0.0.1:8082` (решение владельца: SSH-туннель).
- Именованные тома: `mongo_db`, `mongo_config`, `redis_data`, `elastic_data`, `elastic_logs`, `clearml_logs`, `clearml_config`, `rustfs_data`. Биндами остаются только: `nginx/clearml.conf.template`, `agent-svc.conf`/`agent.conf`, `/var/run/docker.sock`, `/opt/clearml/agent`, `clearml/config/apiserver.conf` (файловый бинд — редактируемый секрет с bcrypt-хэшами fixed_users, решение владельца).
- URL через `${CLEARML_BASE_URL}`; значение по умолчанию в example.env — ТЕКУЩЕЕ `http://10.55.121.15:8443` (переключение на `https://clearml.lenowmain.ru` — фаза 3, когда есть DNS+HAProxy+сертификат). Рендер не должен измениться до фазы 3.
- Версии образов не менять.
- Секреты (RUSTFS_ACCESS_KEY/SECRET_KEY, сервисные креды fileserver) — только через `.env` (example.env — с пустыми значениями и комментариями).
- Проверки: `docker compose config -q` после каждой задачи, меняющей compose; полный стек поднимается в Task 3.

## Review Focus

1. Переименование сервиса `fileserver` → `s3-gateway`: `depends_on` резолвит имена сервисов, а nginx/async_delete — hostname → обязателен network alias `fileserver`; без него nginx отдаст 502. Тест: Task 3 (alias-ping из контейнера webserver) + Task 4 (check 1).
2. Пустые именованные тома на боевом хосте = тихая потеря данных mongo/redis/elastic/артефактов. Локально данных нет (стек не поднимался, `./clearml/data` отсутствует) — локально свежий старт корректен; для боевого хоста обязателен ранбук миграции ДО переключения. Тест: Task 5 (содержание ранбука).
3. Гонка старта: шлюз с `ensure_bucket=true` стартует раньше RustFS → crash-loop (лечится `restart: unless-stopped`, но smoke обязан подтвердить успешный первый старт). Тест: Task 4 (полный прогон на свежем стеке).
4. Сервисные креды fileserver для холодных токенов: `S3GW_SERVICE_USER_KEY/SECRET` пусты → валидация через apiserver не пройдёт → скачивание с не-закэшированным токеном сломается (браузерная кука работает только при настроенных кредах или тёплом redis-кэше). Тест: Task 4 (негативная проверка холодного токена ожидает 401/500, НЕ 200 — фиксируем поведение) + Task 5 (шаг извлечения кредов с боевого хоста).
5. Параметризация URL не должна изменить рендер compose ни на байт (до фазы 3 доступ работает как сейчас). Тест: Task 1 (grep рендера против текущих значений).
6. Файловый бинд `clearml/config/apiserver.conf`: на свежем хосте docker создаст каталог вместо файла → apiserver упадёт. Решение: Step 1b Task 2 (минимальный локальный конфиг до первого `up`). На боевом хосте файл существует (bcrypt-хэши) — бинд read-only, секрет не попадает в именованные тома и не коммитится (.gitignore `clearml/`).

---

### Task 1: Параметризация env + mongo-express на localhost

**Files:**
- Modify: `docker-compose.yaml` (webserver environment, mongo-express ports)
- Modify: `example.env`

**Interfaces:**
- Consumes: —
- Produces: переменная `${CLEARML_BASE_URL}` (используется webserver-URL'ами; в Task 3 не меняётся), `${CLEARML_FILE_PREFIXES}` (уже референсится в compose/apiserver/async_delete, но не определена в example.env), переменные `RUSTFS_ACCESS_KEY`, `RUSTFS_SECRET_KEY`, `S3GW_S3_BUCKET`, `S3GW_AUTH_ENABLED`, `CLEARML_FILESERVER_SERVICE_KEY`, `CLEARML_FILESERVER_SERVICE_SECRET` (добавляются в example.env в Task 3 — в этом таске только BASE_URL и FILE_PREFIXES).

- [ ] **Step 1: Изменить `docker-compose.yaml`**

- `webserver.environment`: заменить хардкод на параметризацию (значения в кавычках — JSON-строки, как сейчас):
  - `WEBSERVER__apiBaseUrl: '"${CLEARML_BASE_URL}/api"'`
  - `WEBSERVER__filesBaseUrl: '"${CLEARML_BASE_URL}/files"'`
  - `WEBSERVER__displayedServerUrls: '{"apiServer":"${CLEARML_BASE_URL}/api","filesServer":"${CLEARML_BASE_URL}/files"}'`
- `mongo-express.ports`: `"8082:8081"` → `"127.0.0.1:8082:8081"` (решение владельца: SSH-туннель).
- Остальное не трогать.

- [ ] **Step 2: Изменить `example.env`**

Добавить:

```env
# Базовый URL сервера ClearML. Фаза 3: переключить на https://clearml.lenowmain.ru
CLEARML_BASE_URL=http://10.55.121.15:8443
CLEARML_FILE_PREFIXES=${CLEARML_BASE_URL}/files
```

- [ ] **Step 3: Проверка рендера**

Run: `cd /home/lenow/actual_project/mlOps_labs/clearml-hub && cp example.env .env && docker compose config -q && docker compose config | grep -E 'apiBaseUrl|filesBaseUrl|displayedServerUrls|8082|CLEARML_FILE_PREFIXES|url_prefixes' -A0`
Expected: `config -q` без ошибок; apiBaseUrl/filesBaseUrl/displayedServerUrls содержат `http://10.55.121.15:8443/api` и `/files` (байт-в-байт как до задачи, кроме кавычек-обёртки JSON — она была и раньше); mongo-express `127.0.0.1:8082:8081`; `url_prefixes: http://10.55.121.15:8443/files`.

ВНИМАНИЕ: если в репозитории уже есть `.env` владельца — НЕ перезаписывать его; использовать `docker compose --env-file example.env config`. Проверить наличие `.env` перед шагом.

- [ ] **Step 4: Commit**

```bash
git add docker-compose.yaml example.env
git commit -m "feat(compose): параметризация URL через CLEARML_BASE_URL, mongo-express только localhost"
```

---

### Task 2: Именованные тома вместо биндов данных

**Files:**
- Modify: `docker-compose.yaml` (volumes всех сервисов + верхний блок `volumes:`)

**Interfaces:**
- Consumes: —
- Produces: именованные тома `mongo_db`, `mongo_config`, `redis_data`, `elastic_data`, `elastic_logs`, `clearml_logs`, `clearml_config` (используются также в Task 3 через `rustfs_data`).

- [ ] **Step 1: Заменить бинды в `docker-compose.yaml`**

| Сервис | Было | Стало |
|---|---|---|
| apiserver | `./clearml/logs:/var/log/clearml` | `clearml_logs:/var/log/clearml` |
| apiserver | `./clearml/config:/opt/clearml/config` | `clearml_config:/opt/clearml/config` + ДОБАВИТЬ файловый бинд `./clearml/config/apiserver.conf:/opt/clearml/config/apiserver.conf:ro` (редактируемый секрет — bcrypt-хэши fixed_users; в том не закапываем, см. Global Constraints) |
| apiserver | `./clearml/data/fileserver:/mnt/fileserver` | УДАЛИТЬ строку (том появится в Task 3 у шлюза не нужен; apiserver не должен иметь доступ к данным) |
| elasticsearch | `./clearml/data/elastic_7:/usr/share/elasticsearch/data` | `elastic_data:/usr/share/elasticsearch/data` |
| elasticsearch | `./elastic_logs:/usr/share/elasticsearch/logs` | `elastic_logs:/usr/share/elasticsearch/logs` |
| mongo | `./clearml/data/mongo_4/db:/data/db` | `mongo_db:/data/db` |
| mongo | `./clearml/data/mongo_4/configdb:/data/configdb` | `mongo_config:/data/configdb` |
| redis | `./clearml/data/redis:/data` | `redis_data:/data` (комментарий «надо убрать данные редиса с диска» удалить — требование выполнено) |
| async_delete | `./clearml/logs:/var/log/clearml` | `clearml_logs:/var/log/clearml` |
| async_delete | `./clearml/config:/opt/clearml/config` | `clearml_config:/opt/clearml/config` |
| fileserver | (не трогать в этом таске — удаляется в Task 3) | — |
| webserver | `./nginx/clearml.conf.template:...` | оставить (редактируемый конфиг) |
| agent-services | docker.sock, /opt/clearml/agent, ./agent-svc.conf | оставить (системные пути/конфиг) |

Добавить в конец файла верхний блок:

```yaml
volumes:
  mongo_db:
  mongo_config:
  redis_data:
  elastic_data:
  elastic_logs:
  clearml_logs:
  clearml_config:
  rustfs_data:
```

(`rustfs_data` объявляется сразу — будет использован в Task 3.)

- [ ] **Step 1b: `.gitignore` + локальный apiserver.conf для свежего старта**

Добавить в `.gitignore` (сейчас там только `.env`):

```
clearml/
elastic_logs/
```

ВАЖНО (fresh start): на свежем хосте `./clearml/` не существует — docker для бинд-источника `./clearml/config/apiserver.conf` создаст КАТАЛОГ, и apiserver упадёт на парсинге. Поэтому до первого `up` создать минимальный локальный файл (в git не попадает — zakryt .gitignore-паттерном `clearml/`; на боевом хосте остаётся файл владельца с bcrypt-хэшами):

```
auth {
    fixed_users {
        enabled: false
    }
}
```

Примечание: apiserver мёржит внешний конфиг поверх дефолтов из образа (`apiserver/config/default/`); каталог `/opt/clearml/config` — тот же, что и у сгенерированного `server.conf` (сервисные креды) — он живёт в именованном томе `clearml_config`.

- [ ] **Step 2: Проверка рендера**

Run: `cd /home/lenow/actual_project/mlOps_labs/clearml-hub && docker compose --env-file example.env config -q && docker compose --env-file example.env config | grep '\./clearml/data' | sort -u`
Expected: `config -q` без ошибок; grep показывает ТОЛЬКО строку fileserver-сервиса (`./clearml/data/fileserver:/mnt/fileserver`) — она удаляется целиком в Task 3. Любая другая строка `./clearml/data` = дефект. Полный контроль: `docker compose --env-file example.env config | grep '\./clearml' | sort -u` показывает только nginx-template, agent-conf, /opt/clearml/agent и fileserver-строки.

- [ ] **Step 3: Commit**

```bash
git add docker-compose.yaml
git commit -m "feat(compose): именованные тома для mongo/redis/elastic/логов/конфигов"
```

---

### Task 3: Сервисы rustfs + s3-gateway вместо fileserver

**Files:**
- Modify: `docker-compose.yaml`
- Modify: `example.env`

**Interfaces:**
- Consumes: тома Task 2 (`rustfs_data` объявлен), образ `clearml-s3-gateway` (build из `./s3-gateway`, фаза 1)
- Produces: hostname `fileserver` (alias) в сети backend; env-переменные `${RUSTFS_ACCESS_KEY}`, `${RUSTFS_SECRET_KEY}`, `${S3GW_S3_BUCKET:-clearml}`, `${S3GW_AUTH_ENABLED:-true}`, `${CLEARML_FILESERVER_SERVICE_KEY:-}`, `${CLEARML_FILESERVER_SERVICE_SECRET:-}` (используются smoke-скриптом Task 4 и ранбуком Task 5)

- [ ] **Step 1: Заменить сервис fileserver на rustfs + s3-gateway в `docker-compose.yaml`**

Удалить сервис `fileserver` целиком. Добавить:

```yaml
  rustfs:
    image: rustfs/rustfs:latest
    networks:
      - backend
    restart: unless-stopped
    environment:
      RUSTFS_ACCESS_KEY: ${RUSTFS_ACCESS_KEY}
      RUSTFS_SECRET_KEY: ${RUSTFS_SECRET_KEY}
    volumes:
      - rustfs_data:/data

  s3-gateway:
    build: ./s3-gateway
    networks:
      backend:
        aliases:
          - fileserver
    restart: unless-stopped
    depends_on:
      - rustfs
      - redis
    environment:
      S3GW_S3_ENDPOINT_URL: http://rustfs:9000
      S3GW_S3_BUCKET: ${S3GW_S3_BUCKET:-clearml}
      S3GW_S3_ACCESS_KEY: ${RUSTFS_ACCESS_KEY}
      S3GW_S3_SECRET_KEY: ${RUSTFS_SECRET_KEY}
      S3GW_AUTH_ENABLED: ${S3GW_AUTH_ENABLED:-true}
      S3GW_REDIS_HOST: redis
      S3GW_API_SERVER_HOST: http://apiserver:8008
      S3GW_SERVICE_USER_KEY: ${CLEARML_FILESERVER_SERVICE_KEY:-}
      S3GW_SERVICE_SECRET_KEY: ${CLEARML_FILESERVER_SERVICE_SECRET:-}
```

Правки ссылок на fileserver:
- `apiserver.depends_on`: `fileserver` → `s3-gateway`
- `apiserver.environment`: удалить строку `CLEARML__apiserver__pre_populate__artifacts_path: "/mnt/fileserver"` (pre_populate отключён, путь мёртв)
- `async_delete.depends_on`: `fileserver` → `s3-gateway`
- `webserver.environment.NGINX_FILESERVER_ADDRESS: http://fileserver:8081` — НЕ менять (alias)
- `async_delete.entrypoint --fileserver-host http://fileserver:8081` — НЕ менять (alias)

- [ ] **Step 2: Добавить переменные в `example.env`**

```env
# RustFS (S3-хранилище артефактов). Креды — обязательны, генерировать сильные.
RUSTFS_ACCESS_KEY=
RUSTFS_SECRET_KEY=
S3GW_S3_BUCKET=clearml
# true — эмуляция авторизации fileserver (Bearer/cookie + redis-кэш)
S3GW_AUTH_ENABLED=true
# Сервисные креды fileserver из сгенерированного конфига apiserver
# (извлечение: docs/migration-runbook.md, шаг «сервисные креды»).
# Пустые => холодные токены не будут валидироваться через apiserver (см. Review Focus 4).
CLEARML_FILESERVER_SERVICE_KEY=
CLEARML_FILESERVER_SERVICE_SECRET=
```

- [ ] **Step 3: Проверка рендера и первый старт**

Run: `cd /home/lenow/actual_project/mlOps_labs/clearml-hub && RUSTFS_ACCESS_KEY=dev RUSTFS_SECRET_KEY=devpass docker compose --env-file example.env config -q && RUSTFS_ACCESS_KEY=dev RUSTFS_SECRET_KEY=devpass docker compose --env-file example.env up -d --build && sleep 30 && RUSTFS_ACCESS_KEY=dev RUSTFS_SECRET_KEY=devpass docker compose --env-file example.env ps`
Expected: все сервисы Up (s3-gateway не в crash-loop; при гонке с rustfs допустим один рестарт — `restart: unless-stopped`); `docker compose logs s3-gateway` без Traceback (bucket created / Uvicorn running).

- [ ] **Step 4: Проверка alias**

Run: `docker compose exec -T webserver python3 -c "import urllib.request; print(urllib.request.urlopen('http://fileserver:8081/', timeout=5).read().decode())"`
Expected: `OK`. (Если в webserver-образе нет curl — используем python3, как выше.)

- [ ] **Step 5: Commit**

```bash
git add docker-compose.yaml example.env
git commit -m "feat(compose): rustfs + s3-gateway (alias fileserver) вместо контейнера fileserver"
```

---

### Task 4: Smoke-скрипт end-to-end (nginx → gateway → RustFS)

**Files:**
- Create: `scripts/smoke-test.sh`

**Interfaces:**
- Consumes: поднятый стек Task 3; env `${RUSTFS_ACCESS_KEY}`, `${RUSTFS_SECRET_KEY}`, `${S3GW_S3_BUCKET}`, `SMOKE_BASE_URL` (по умолчанию `http://localhost:8443` — локально webserver слушает 8443 на хосте; на боевом хосте переопределяется)
- Produces: `scripts/smoke-test.sh` — воспроизводимая проверка (используется также на боевом хосте после миграции); nonzero exit при любом провале

- [ ] **Step 1: Написать `scripts/smoke-test.sh`**

Bash, `set -euo pipefail`, запуск из корня репозитория, STACK="${STACK:-docker compose --env-file example.env}" (позволяет переопределить env-file). Проверки (каждая — явный expect + имя; хелпер `check` как в s3-gateway/scripts/integration-test.sh):

1. `check_alias`: `docker compose exec -T webserver python3 -c "import urllib.request; print(urllib.request.urlopen('http://fileserver:8081/', timeout=5).read().decode())"` → `OK`.
2. `check_upload`: подготовить временный файл `/tmp/s3gw_smoke.txt` (случайный контент); `docker compose exec -T redis redis-cli SET token_smoke '{"company": "default", "user": "smoke"}'`; затем `curl -sf -X POST -H "Authorization: Bearer token_smoke" -F "smoke/test.txt=@/tmp/s3gw_smoke.txt" "${BASE}/files/"` → 200, тело содержит `smoke/test.txt`. (BASE = `http://localhost:8443`.)
3. `check_download`: `curl -sf -H "Authorization: Bearer token_smoke" "${BASE}/files/smoke/test.txt"` → контент равен временному файлу.
4. `check_range`: `curl -sf -D - -o /tmp/s3gw_range.bin -H "Authorization: Bearer token_smoke" -H "Range: bytes=0-3" "${BASE}/files/smoke/test.txt"` → 206, `Content-Range: bytes 0-3/<len>`, тело = первые 4 байта.
5. `check_no_token_401`: `curl -s -o /dev/null -w "%{http_code}" "${BASE}/files/smoke/test.txt"` → `401`.
6. `check_object_in_rustfs`: `docker compose exec -T s3-gateway python3 -c` со списком ключей бакета через boto3 (path-style, env из контейнера: `S3GW_S3_ENDPOINT_URL`, `S3GW_S3_BUCKET`, `S3GW_S3_ACCESS_KEY`, `S3GW_S3_SECRET_KEY`; `boto3.client(..., config=Config(s3={"addressing_style": "path"})).list_objects_v2`) → `smoke/test.txt` присутствует.
7. `check_delete`: `curl -sf -X DELETE -H "Authorization: Bearer token_smoke" "${BASE}/files/smoke/test.txt"` → 200; затем `curl -s -o /dev/null -w "%{http_code}" -H "Authorization: Bearer token_smoke" "${BASE}/files/smoke/test.txt"` → `404`.
8. Итог `ALL SMOKE CHECKS PASSED`, cleanup временных файлов (trap EXIT), exit 0.

Важно по check_upload: nginx `location /files` + `rewrite ^/files$ /` → POST на `${BASE}/files/` проксируется на `POST /` шлюза; multipart-поле = путь (протокол SDK: `MultipartEncoder(fields={path: ...})`, POST на базовый URL контейнера). BASE = `${SMOKE_BASE_URL:-http://localhost:8443}`.

Важно по порядку: apiserver при старте выполняет FLUSHDB на общем Redis — токен `token_smoke` сеедится в redis-cli СТРОГО после полного старта стека (check 2 выполняется после `up -d` и ожидания готовности), поэтому FLUSHDB его не сотрёт. Не переносить сеед раньше старта.

- [ ] **Step 2: Прогон**

Run: `cd /home/lenow/actual_project/mlOps_labs/clearml-hub && bash scripts/smoke-test.sh` (стек из Task 3 должен быть поднят; RUSTFS_ACCESS_KEY/SECRET те же, что при up)
Expected: `ALL SMOKE CHECKS PASSED` (8 проверок). При провале — диагностика: `docker compose logs s3-gateway rustfs webserver`.

- [ ] **Step 3: Commit**

```bash
git add scripts/smoke-test.sh
git commit -m "test(compose): smoke-проверка nginx→gateway→rustfs (upload/download/range/401/delete)"
```

---

### Task 5: Ранбук миграции данных для боевого хоста

**Files:**
- Create: `docs/migration-runbook.md`

**Interfaces:**
- Consumes: имена томов Task 2/3, env-переменные Task 3
- Produces: документ с пошаговой процедурой переключения боевого хоста (не исполняется в этом плане)

- [ ] **Step 1: Написать `docs/migration-runbook.md`**

Структура (русская, команды копiable):
1. **Предусловия**: версия compose с фазами 1–2; место на диске под копию старых данных; время простоя.
2. **Останов стека**: `docker compose down` (БЕЗ `-v`!).
3. **Извлечение сервисных кредов fileserver** (если на хосте был рабочий стек с auth): `docker compose run --rm apiserver cat /opt/clearml/config/server.conf | grep -A3 'fileserver:'` → подставить в `.env` как `CLEARML_FILESERVER_SERVICE_KEY/SECRET`. (Если кредлы не найдены — зафиксировать выбор: либо сгенерировать и прописать в apiserver через UI/БД, либо `S3GW_AUTH_ENABLED=false` как временная мера с осознанием риск-профиля: файлы становятся доступны без токена всем, кто видит URL.)
4. **Миграция БД** (для каждого тома): `docker run --rm -v <абс-путь-старого-бинда>:/src:ro -v <проект>_<том>:/dst alpine sh -c "cp -a /src/. /dst/"`, где `<проект>` = имя каталога (например `clearml-hub`), тома: `mongo_db` ← `clearml/data/mongo_4/db`, `mongo_config` ← `clearml/data/mongo_4/configdb`, `redis_data` ← `clearml/data/redis`, `elastic_data` ← `clearml/data/elastic_7` (после копирования: `docker run --rm -v clearml-hub_elastic_data:/data alpine chown -R 1000:0 /data` — elasticsearch требует uid 1000). Альтернатива «начисто»: пропустить шаг (данные БД не переносятся). **ОБЯЗАТЕЛЬНО при миграции БД**: также скопировать старый `clearml/config/server.conf` (сгенерированные сервисные креды) в том `clearml_config` (`-v <абс-путь>/clearml/config/server.conf:/dst/server.conf`), иначе apiserver сгенерирует НОВЫЕ сервисные креды — в этом случае повторить шаг 3 (извлечение кредов для шлюза) и перепрогнать smoke-тест.
5. **Миграция артефактов** (опционально, решение владельца — перенос или начисто): поднять только rustfs (`docker compose up -d rustfs`), затем через временный контейнер mc: `docker run --rm --network <проект>_backend -e MC_HOST_local="http://${RUSTFS_ACCESS_KEY}:${RUSTFS_SECRET_KEY}@rustfs:9000" -v <абс-путь>/clearml/data/fileserver:/src:ro minio/mc mc mirror --overwrite /src local/<bucket>`; проверка: `mc ls --recursive local/<bucket> | wc -l` против `find clearml/data/fileserver -type f | wc -l`.
6. **Старт нового стека**: `docker compose up -d --build`; **сразу после — `docker compose restart webserver`** (nginx кэширует DNS-имена апстримов при старте; после recreate контейнеров s3-gateway/rustfs старый IP в кэше nginx → 404/502 на `/files/*`; полноценный фикс через `resolver` + variable `proxy_pass` — вне scope фазы 2, stock-шаблон образа); проверка `docker compose ps`; запуск `bash scripts/smoke-test.sh`.
7. **Проверка приложения**: вход в UI, список задач/экспериментов на месте (если БД мигрировала), открытие артефактов (если мигрировали).
8. **Откат**: старые bind-данные НЕ удалять до полной проверки; откат = `git checkout` compose-файла предыдущей версии + `docker compose up -d` (старый fileserver снова читает ./clearml/data).
9. **После проверки**: удалить старые каталоги `./clearml/data` (или заархивировать) — вручную, явно.

- [ ] **Step 2: Commit**

```bash
git add docs/migration-runbook.md
git commit -m "docs: ранбук миграции данных на именованные тома + RustFS"
```