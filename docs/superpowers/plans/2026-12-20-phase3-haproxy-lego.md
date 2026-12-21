# Phase 3: HAProxy + lego (wildcard TLS) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Опубликовать стек ClearML через HAProxy по доменам `*.clearml.lenowmain.ru` с wildcard-сертификатом Let's Encrypt (lego, DNS-01 через Regru) и автообновлением.

**Architecture:** HAProxy — единственная точка публикации (80/443), терминирует TLS и маршрутизирует по Host: `clearml.lenowmain.ru` → webserver:80, `s3-web.clearml.lenowmain.ru` → rustfs:9001 (консоль), `lb.clearml.lenowmain.ru` → stats под basic-auth, чужие Host → 421. lego выпускает/продлевает wildcard-сертификат (DNS-01, домен указывать на хост не требуется), ofelia запускает lego каждые 12ч, deploy-hook кладёт pem в общий том и делает reload через master-socket. Сертификаты и данные lego — именованные тома; конфиги — ro-бинды.

**Tech Stack:** haproxy:3.4-alpine, goacme/lego:v5.2.2, mcuadros/ofelia:latest, alpine:3.20 (bootstrap), docker compose.

**Spec:** `docs/superpowers/specs/2026-12-20-clearml-s3-gateway-design.md`, раздел «Фаза 3» (строки 200–217). Референс реализации: `~/actual_project/remna-cluster/haproxy` (скрипты run-lego.sh / deploy-haproxy.sh / bootstrap-selfsigned.sh, compose с ofelia).

## Global Constraints

- После любой правки compose: `docker compose config -q` должно проходить без ошибок.
- Секреты не коммитятся: Regru-креды и пароли — только в `.env` (gitignored); сгенерированный `haproxy/haproxy.cfg` — в `.gitignore`; certs/lego-data — именованные тома (не бинды).
- Домены строго: `clearml.lenowmain.ru`, `s3-web.clearml.lenowmain.ru`, `lb.clearml.lenowmain.ru`. Wildcard: `*.clearml.lenowmain.ru` + apex.
- Публикация на хост только 80/443 (сервис haproxy). Port 8443 у webserver убирается (Task 4).
- mongo-express наружу не публикуется (остаётся `127.0.0.1:8082`, SSH-туннель) — не трогать.
- Образы: `haproxy:3.4-alpine`, `goacme/lego:v5.2.2`, `alpine:3.20`, `mcuadros/ofelia:latest` (как в референсе).
- `haproxy/haproxy.cfg` генерируется ТОЛЬКО рендерером `scripts/render_haproxy_cfg.py` из Jinja-шаблона `haproxy/haproxy.cfg.j2` (окружение `clearml-tools` + `jinja2`); envsubst/shell-подстановки в конфиг не использовать.
- Ветка: `feature/phase3-haproxy-lego` от `feature/compose-integration` (создаётся в Task 1, шаг 1).
- Факты, проверенные на живом стеке (использовать как есть): webserver отвечает 200 на `GET /`; RustFS-консоль отвечает 200 на `GET /rustfs/console/` (порт 9001), а корень `/` — 403 (health-check бэкенда консоли обязан целить в `/rustfs/console/`).

## Review Focus

- Первый старт HAProxy до первого выпуска сертификата: каталог `/certs` пуст → bootstrap-selfsigned pem, чтобы `strict-sni`-бинд поднялся. → Task 1, проверка «haproxy Up + bootstrap pem существует».
- Чужой Host/SNI: запрос с неизвестным Host не должен попадать на бэкенды → 421. → Task 1, проверка `be_deny`.
- Продление сертификата без рестарта HAProxy: deploy-hook копирует pem и делает reload через master-socket. → Task 3, проверка hook-скрипта на подставном pem.
- Stats закрыт без креденшелов и открыт с ними: 401 → 200. → Task 2.
- Пересоздание webserver/rustfs не роняет маршрутизацию (stale-DNS в HAProxy): резолвер docker DNS + `init-addr none`. → Task 1, проверка «restart webserver → сразу curl через haproxy = 200».
- Большая загрузка артефакта через HAProxy (таймауты/буферы): smoke-upload через https на домене. → Task 4.

---

### Task 1: HAProxy — маршрутизация и TLS-терминация

**Files:**
- Create: `haproxy/haproxy.cfg.j2` (Jinja-шаблон; рендерит `scripts/render_haproxy_cfg.py`)
- Create: `scripts/render_haproxy_cfg.py` (рендерер .env -> haproxy.cfg)
- Create: `haproxy/scripts/bootstrap-certs.sh`
- Modify: `docker-compose.yaml` (сервисы `haproxy`, `bootstrap`; том `haproxy_certs`)
- Modify: `Makefile` (цель `bootstrap-certs`)
- Modify: `.gitignore` (добавить `haproxy/haproxy.cfg`)

**Interfaces:**
- Consumes: существующий стек (сервисы `webserver`, `rustfs` в сети `backend`).
- Produces: compose-сервис `haproxy` (порты 80/443, сеть backend); том `haproxy_certs` (pem-каталог + `haproxy-master.sock`); сгенерированный `haproxy/haproxy.cfg` рендерером `scripts/render_haproxy_cfg.py` (make-цель `haproxy-cfg` появится в Task 2 — в Task 1 скрипт вызывается напрямую); скрипт-профиль `bootstrap`.

- [ ] **Step 1: Ветка**

```bash
git checkout -b feature/phase3-haproxy-lego
```

- [ ] **Step 2: `haproxy/haproxy.cfg.j2`**

Содержимое — точный deliverable (домены/порты/пути проверок зафиксированы выше; Jinja-переменные `{{ stats_user }}`/`{{ stats_hash }}` подставит `scripts/render_haproxy_cfg.py`):

```text
# Шаблон конфига HAProxy (Jinja). Генерация: scripts/render_haproxy_cfg.py (.env -> haproxy.cfg)
# Jinja-переменные: stats_user, stats_hash (openssl passwd -6 либо литерал !disabled!)

global
    ssl-default-bind-options ssl-min-ver TLSv1.2
    ssl-default-bind-ciphersuites TLS_AES_128_GCM_SHA256:TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256
    ssl-default-bind-ciphers ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305

resolvers docker
    parse-resolv-conf
    hold valid 10s

defaults
    mode http
    option dontlognull
    option forwardfor
    timeout connect 10s
    timeout client 3000s
    timeout server 3000s
    timeout http-request 30s
    timeout queue 30s
    timeout tunnel 1h

userlist StatsUsers
    user {{ stats_user }} password {{ stats_hash }}

frontend fe_http
    bind *:80
    http-request redirect scheme https code 308

frontend fe_https
    bind *:443 ssl crt /certs/ alpn h2,http/1.1 strict-sni
    http-response set-header Strict-Transport-Security "max-age=31536000"
    acl host_clearml hdr(host) -i clearml.lenowmain.ru
    acl host_s3web   hdr(host) -i s3-web.clearml.lenowmain.ru
    acl host_lb      hdr(host) -i lb.clearml.lenowmain.ru
    use_backend be_clearml if host_clearml
    use_backend be_s3web   if host_s3web
    use_backend be_stats   if host_lb
    default_backend be_deny

backend be_clearml
    http-request set-header X-Forwarded-Proto https
    server webserver webserver:80 resolvers docker resolve-prefer ipv4 init-addr none check

backend be_s3web
    option httpchk GET /rustfs/console/
    server rustfs_console rustfs:9001 resolvers docker resolve-prefer ipv4 init-addr none check

backend be_stats
    stats enable
    stats uri /
    stats refresh 10s
    acl auth_ok http_auth(StatsUsers)
    http-request auth realm "HAProxy Stats" unless auth_ok

backend be_deny
    http-request return status 421 content-type text/plain string "Misdirected Request"
```

- [ ] **Step 3: Рендерер `scripts/render_haproxy_cfg.py`**

Контракт (точно): читает `.env` в корне репозитория (простой парсинг `KEY=VALUE`,
комментарии/пустые строки игнорируются); берёт `HAPROXY_STATS_USER` (default `admin`)
и `HAPROXY_STATS_PASS`; хэш — `openssl passwd -6` (subprocess); **если пароль пуст —
хэш равна литералу `!disabled!`** (юзер есть, логин всегда 401 — состояние Task 1
до ввода кредов в Task 2). Рендерит `haproxy/haproxy.cfg.j2` (jinja2, переменные
`stats_user`, `stats_hash`) в `haproxy/haproxy.cfg`. Запуск:
`conda run -n clearml-tools python scripts/render_haproxy_cfg.py`; зависимость
единоразово: `conda run -n clearml-tools pip install jinja2` (отметить в docstring).

- [ ] **Step 4: `haproxy/scripts/bootstrap-certs.sh`** (запускается ВНУТРИ контейнера alpine, путь каталога — `/certs`)

```sh
#!/bin/sh
# Заглушка self-signed для ПЕРВОГО старта HAProxy (иначе strict-sni + пустой
# каталог = бинд не поднимается). Идемпотентно: если *.pem уже есть — выход 0.
set -eu
if ls /certs/*.pem >/dev/null 2>&1; then
  echo "certs already present — skip"
  exit 0
fi
apk add --no-cache openssl >/dev/null
TMP=$(mktemp -d)
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:secp384r1 -nodes \
  -keyout "$TMP/key.pem" -out "$TMP/cert.pem" \
  -days 1 -subj "/CN=bootstrap.invalid" >/dev/null 2>&1
cat "$TMP/cert.pem" "$TMP/key.pem" > /certs/_bootstrap.pem
chmod 600 /certs/_bootstrap.pem
rm -rf "$TMP"
echo "created /certs/_bootstrap.pem"
```

- [ ] **Step 5: compose — сервисы `haproxy` и `bootstrap`, том `haproxy_certs`**

В `services` (перед `networks:`):

```yaml
  haproxy:
    image: haproxy:3.4-alpine
    restart: unless-stopped
    user: root # как в референсе: детерминированный бинд 80/443 внутри контейнера
    networks:
      - backend
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./haproxy/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro
      - haproxy_certs:/certs
    command:
      - "-W"
      - "-f"
      - "/usr/local/etc/haproxy/haproxy.cfg"
      - "-S"
      - "/certs/haproxy-master.sock,mode,600"
    depends_on:
      - webserver
      - rustfs

  bootstrap:
    profiles: ["bootstrap"]
    image: alpine:3.20
    volumes:
      - haproxy_certs:/certs
      - ./haproxy/scripts:/scripts:ro
    entrypoint: ["/bin/sh", "/scripts/bootstrap-certs.sh"]
```

В `volumes:` добавить `haproxy_certs:`.

- [ ] **Step 6: Makefile — цель `bootstrap-certs` + `.gitignore`**

```makefile
bootstrap-certs:
	$(COMPOSE) --profile bootstrap run --rm bootstrap
```

В `.gitignore` добавить строку `haproxy/haproxy.cfg`.

- [ ] **Step 7: Генерация cfg (скриптом напрямую; make-цель появится в Task 2) и запуск**

```bash
conda run -n clearml-tools python scripts/render_haproxy_cfg.py
docker compose config -q
make bootstrap-certs
docker compose up -d haproxy
```

Ожидание: `docker compose ps haproxy` → Up (healthy не обязателен); `docker compose exec haproxy ls /certs/` → `_bootstrap.pem`.

- [ ] **Step 8: Проверки маршрутизации (через --resolve на 127.0.0.1)**

```bash
curl -sk -o /dev/null -w '%{http_code}\n' --resolve clearml.lenowmain.ru:443:127.0.0.1 https://clearml.lenowmain.ru/          # 200
curl -sk -o /dev/null -w '%{http_code}\n' --resolve s3-web.clearml.lenowmain.ru:443:127.0.0.1 https://s3-web.clearml.lenowmain.ru/rustfs/console/   # 200
curl -sk -o /dev/null -w '%{http_code}\n' https://127.0.0.1/ -H 'Host: evil.example'                                            # 421
curl -s  -o /dev/null -w '%{http_code}\n' http://127.0.0.1/ -H 'Host: clearml.lenowmain.ru'                                    # 308
curl -sk -o /dev/null -w '%{http_code}\n' --resolve lb.clearml.lenowmain.ru:443:127.0.0.1 https://lb.clearml.lenowmain.ru/     # 401 (placeholder-хэш)
```

Ожидаемо: 200, 200, 421, 308, 401.

- [ ] **Step 9: Проверка резолвера (stale-DNS)**

```bash
docker compose restart webserver && sleep 5
curl -sk -o /dev/null -w '%{http_code}\n' --resolve clearml.lenowmain.ru:443:127.0.0.1 https://clearml.lenowmain.ru/   # 200 (или 503 до подъёма, затем снова 200)
```

Повторный curl через 30с обязателен = 200: HAProxy перерезолвил новый IP webserver.

- [ ] **Step 10: Commit**

```bash
git add haproxy/ scripts/render_haproxy_cfg.py docker-compose.yaml Makefile .gitignore
git commit -m "feat(phase3): HAProxy — host-based routing + TLS termination (bootstrap self-signed)"
```

---

### Task 2: Stats basic-auth из `.env`

**Files:**
- Modify: `example.env` (HAPROXY_STATS_USER / HAPROXY_STATS_PASS)
- Modify: `Makefile` (в `env` — генерация случайного `HAPROXY_STATS_PASS`; новая цель `haproxy-cfg`)

**Interfaces:**
- Consumes: рендерер `scripts/render_haproxy_cfg.py` и шаблон `haproxy/haproxy.cfg.j2` (Task 1); `.env` с `HAPROXY_STATS_USER/PASS`.
- Produces: make-цель `haproxy-cfg` (идемпотентная регенерация `haproxy/haproxy.cfg`); применённый cfg у контейнера `haproxy` (после правки — `docker compose restart haproxy`).

- [ ] **Step 1: `example.env` — добавить блок**

```env
# HAProxy stats (lb.clearml.lenowmain.ru). Хэш для haproxy.cfg генерирует make haproxy-cfg.
HAPROXY_STATS_USER=admin
HAPROXY_STATS_PASS=
```

- [ ] **Step 2: Makefile — генерация пароля в `env`**

В цель `env` добавить генерацию `HP=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 24)` и sed-строку `-e "s|^HAPROXY_STATS_PASS=.*|HAPROXY_STATS_PASS=$$HP|"`.

- [ ] **Step 3: Makefile — цель `haproxy-cfg`**

```makefile
haproxy-cfg:
	@test -f $(ENV_FILE) || { echo "$(ENV_FILE) нет — make env"; exit 1; }
	conda run -n clearml-tools python scripts/render_haproxy_cfg.py
	@echo "OK: haproxy/haproxy.cfg сгенерирован. Применить: $(COMPOSE) restart haproxy"
```

- [ ] **Step 4: Проверка**

```bash
make haproxy-cfg && docker compose restart haproxy
U=$$(grep ^HAPROXY_STATS_USER= .env | cut -d= -f2); P=$$(grep ^HAPROXY_STATS_PASS= .env | cut -d= -f2)
curl -sk -o /dev/null -w '%{http_code}\n' --resolve lb.clearml.lenowmain.ru:443:127.0.0.1 https://lb.clearml.lenowmain.ru/            # 401
curl -sk -u "$$U:wrongpass" -o /dev/null -w '%{http_code}\n' --resolve lb.clearml.lenowmain.ru:443:127.0.0.1 https://lb.clearml.lenowmain.ru/   # 401
curl -sk -u "$$U:$$P" -o /dev/null -w '%{http_code}\n' --resolve lb.clearml.lenowmain.ru:443:127.0.0.1 https://lb.clearml.lenowmain.ru/ # 200
```

- [ ] **Step 5: Commit**

```bash
git add example.env Makefile
git commit -m "feat(phase3): stats basic-auth — генерация haproxy.cfg из .env (make haproxy-cfg)"
```

---

### Task 3: lego + ofelia — выпуск и продление wildcard-сертификата

**Files:**
- Create: `haproxy/scripts/run-lego.sh`
- Create: `haproxy/scripts/deploy-haproxy.sh`
- Modify: `docker-compose.yaml` (сервисы `lego`, `ofelia`; том `lego_data`)
- Modify: `example.env` (LEGO_SERVER / LEGO_EMAIL / REGRU_USERNAME / REGRU_PASSWORD)
- Modify: `Makefile` (цель `cert`)

**Interfaces:**
- Consumes: том `haproxy_certs` (каталог pem + `haproxy-master.sock`, Task 1); env `HAPROXY_CERTS_DIR=/certs`, `HAPROXY_CONTAINER` не нужен (reload через socat по сокету).
- Produces: compose-сервис `lego` (container_name `clearml-lego`), `ofelia` (job-run `@every 12h` → `clearml-lego`); том `lego_data`; make-цель `cert` (ручной запуск выпуска/продления).

- [ ] **Step 1: `haproxy/scripts/run-lego.sh`** — адаптация референса (`~/actual_project/remna-cluster/haproxy/scripts/run-lego.sh`) с изменениями: default `LEGO_SERVER` — **продовой** Let's Encrypt (`https://acme-v02.api.letsencrypt.org/directory`), `--key-type ec384`, `--dns regru`, `--pem`, `--renew-days "$RENEW_DAYS"`, `--deploy-hook /scripts/deploy-haproxy.sh`, `apk add --no-cache socat` перед запуском (как в референсе). Обязательные env: `LEGO_EMAIL`, `LEGO_DOMAINS`, `LEGO_CERT_NAME` (проверка `: "${VAR:?...}"`).

- [ ] **Step 2: `haproxy/scripts/deploy-haproxy.sh`** — адаптация референса с изменениями: без `chown 99:99` (haproxy работает от root); atomic `cp` → `chmod 600` → `mv`; маркер `date -Iseconds > $LEGO_PATH/.last-success`; reload через `socat -t 10 stdio UNIX-CONNECT:$HAPROXY_CERTS_DIR/haproxy-master.sock`, успех по `Success=1` в выводе (как в референсе).

- [ ] **Step 3: compose — сервисы `lego` и `ofelia`, том `lego_data`**

```yaml
  lego:
    image: goacme/lego:v5.2.2
    container_name: clearml-lego
    restart: "no"
    entrypoint: ["/bin/sh", "/scripts/run-lego.sh"]
    environment:
      LEGO_PATH: /data
      LEGO_CERT_NAME: clearml.lenowmain.ru
      LEGO_DOMAINS: clearml.lenowmain.ru,*.clearml.lenowmain.ru
      LEGO_SERVER: ${LEGO_SERVER:-https://acme-v02.api.letsencrypt.org/directory}
      LEGO_EMAIL: ${LEGO_EMAIL}
      REGRU_USERNAME: ${REGRU_USERNAME}
      REGRU_PASSWORD: ${REGRU_PASSWORD}
      RENEW_DAYS: "30"
      HAPROXY_CERTS_DIR: /certs
      LEGO_DISABLE_CNAME_SUPPORT: "true"
    volumes:
      - lego_data:/data
      - haproxy_certs:/certs
      - ./haproxy/scripts:/scripts:ro
    depends_on:
      haproxy:
        condition: service_started

  ofelia:
    image: mcuadros/ofelia:latest
    restart: unless-stopped
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    command: daemon --docker
    labels:
      ofelia.job-run.lego-job.schedule: "@every 12h"
      ofelia.job-run.lego-job.container: "clearml-lego"
```

В `volumes:` добавить `lego_data:`. В `example.env` добавить:

```env
# Let's Encrypt (lego DNS-01 через Regru). Первый выпуск: make cert (см. runbook, раздел 10).
LEGO_SERVER=https://acme-v02.api.letsencrypt.org/directory
LEGO_EMAIL=
REGRU_USERNAME=
REGRU_PASSWORD=
```

- [ ] **Step 4: Makefile — цель `cert`**

```makefile
cert:
	$(COMPOSE) run --rm lego
```

- [ ] **Step 5: Проверки**

```bash
sh -n haproxy/scripts/run-lego.sh && sh -n haproxy/scripts/deploy-haproxy.sh   # синтаксис
docker compose config -q
# wiring-проверка с фиктивными кредами: lego должен дойти до DNS-челленджа и
# контролируемо упасть на авторизации Regru (цепочка env->скрипт->lego жива)
LEGO_EMAIL=test@example.com REGRU_USERNAME=x REGRU_PASSWORD=y \
  docker compose run --rm -e LEGO_EMAIL -e REGRU_USERNAME -e REGRU_PASSWORD lego
# ожидаемо: вывод lego с ошибкой DNS-провайдера, НЕ "command not found"/`: parameter null`
```

- [ ] **Step 6: Проверка deploy-hook на валидном self-signed pem (без Let's Encrypt)**

Подставной pem должен быть ВАЛИДНЫМ (openssl), иначе reload HAProxy отклонит
его и проверка солжёт. Генерируем внутри lego-образа, прогоняем hook, ждём
`Success=1` (сокет haproxy виден из общего тома, если haproxy поднят), затем
чистим подставной pem из тома.

```bash
docker compose run --rm --entrypoint /bin/sh lego -c "
  apk add --no-cache openssl socat >/dev/null &&
  mkdir -p /data/certificates &&
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:secp384r1 -nodes \
    -keyout /tmp/k.pem -out /tmp/c.pem -days 1 -subj /CN=hook-test.invalid >/dev/null 2>&1 &&
  cat /tmp/c.pem /tmp/k.pem > /data/certificates/clearml.lenowmain.ru.pem &&
  LEGO_CERT_NAME=clearml.lenowmain.ru LEGO_PATH=/data HAPROXY_CERTS_DIR=/certs \
    sh /scripts/deploy-haproxy.sh"
# ожидаемо: '[deploy-haproxy] ... готов (size=...)' и 'HAProxy reload (Success=1) -> OK'
# cleanup подставного pem из общего тома:
docker run --rm -v clearml-hub_haproxy_certs:/c alpine sh -c 'rm -f /c/clearml.lenowmain.ru.pem'
docker compose restart haproxy   # вернуть bootstrap-состояние
```

- [ ] **Step 7: Commit**

```bash
git add haproxy/scripts/ docker-compose.yaml example.env Makefile
git commit -m "feat(phase3): lego DNS-01 (Regru) + ofelia 12h + deploy-hook с reload через master-socket"
```

---

### Task 4: Cutover — HAProxy как единственная точка входа + runbook

**Files:**
- Modify: `docker-compose.yaml` (убрать `ports: "8443:80"` у webserver)
- Modify: `example.env` (`CLEARML_BASE_URL` default → `https://clearml.lenowmain.ru`)
- Modify: `docs/migration-runbook.md` (новый раздел 10 «HAProxy, домены, TLS»)

**Interfaces:**
- Consumes: всё из Task 1–3.
- Produces: ранбук-раздел для владельца (DNS-записи, первый выпуск, продление, откат); smoke-проверка через HAProxy.

**Предусловие владельца (вне кода):** DNS A/AAAA-записи `clearml.lenowmain.ru`, `s3-web`, `lb` → публичный IP хоста; `LEGO_EMAIL`/`REGRU_*` заполнены в `.env`. До выполнения — Task 4 проверяется локально через `/etc/hosts`.

- [ ] **Step 1: compose — убрать публикацию 8443 у webserver**

Удалить блок `ports:` (`- "8443:80"`) у сервиса `webserver`. `docker compose config -q`.

- [ ] **Step 2: `example.env` — `CLEARML_BASE_URL=https://clearml.lenowmain.ru`** (заменить текущий default; `CLEARML_FILE_PREFIXES` уже выводится из него).

- [ ] **Step 3: Runbook — раздел 10**

Содержание (кратко, точные команды — в плане исполнителя ранбука): таблица доменов; порядок первого запуска (`make env` → `make haproxy-cfg` → `make bootstrap-certs` → `docker compose up -d` → заполнить Regru-креды → `make cert` → проверка `docker run --rm -v clearml-hub_haproxy_certs:/c alpine ls /c`); проверка продления (ofelia 12ч, `make cert` вручную, маркер `/data/.last-success` в томе `lego_data`); smoke через домен; **откат**: вернуть `- "8443:80"` webserver (в течение перехода старый путь `http://IP:8443` остаётся рабочим, пока п.1 не выполнен); примечание: `make webserver-restart` остаётся обязательным после recreate s3-gateway (stale-DNS nginx webserver — не чинится из-за шаблона образа, в бэклоге).

- [ ] **Step 4: Локальная E2E-проверка через HAProxy**

**Предусловие:** выпущен настоящий сертификат (`make cert` с реальными кредами Regru в `.env`). DNS-01 не требует A-записи, поэтому сертификат можно получить и до переключения DNS; без него smoke через https не пройдёт (bootstrap self-signed curl не примет).

```bash
echo "127.0.0.1 clearml.lenowmain.ru" | sudo tee -a /etc/hosts   # локально, до DNS
STACK="docker compose" SMOKE_BASE_URL=https://clearml.lenowmain.ru bash scripts/smoke-test.sh
# upload крупного файла через haproxy (таймауты/буферы):
dd if=/dev/urandom of=/tmp/big.bin bs=1M count=20
docker compose exec -T redis redis-cli SET token_token_smoke '{"company": "default", "user": "smoke"}' >/dev/null
curl -sk -H "Authorization: Bearer token_smoke" -F "big/test.bin=@/tmp/big.bin" \
  https://clearml.lenowmain.ru/files/    # ожидаемо 200
curl -sk -o /dev/null -w '%{http_code}\n' -X DELETE -H "Authorization: Bearer token_smoke" \
  https://clearml.lenowmain.ru/files/big/test.bin    # ожидаемо 200
docker compose exec -T redis redis-cli DEL token_token_smoke >/dev/null
rm -f /tmp/big.bin
sudo sed -i '/clearml.lenowmain.ru/d' /etc/hosts
```

- [ ] **Step 5: Commit**

```bash
git add docker-compose.yaml example.env docs/migration-runbook.md
git commit -m "feat(phase3): cutover — webserver без 8443, BASE_URL на домен, runbook §10"
```

---

## Post-plan (вне задач плана, на стороне владельца)

- DNS-записи и публичнаядостижимость хоста (спека, строка 214).
- Реальный первый `make cert` на боевом хосте (нужны настоящие Regru-креды; старые из `lego.env.expl` референса ротировать).
- Бэклог, оставшийся не закрытым намеренно: пин `rustfs:latest`, stale-DNS в nginx webserver.