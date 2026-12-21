# Развёртывание ClearML Hub на реальном VPS

Инструкция для чистого VPS (фаза 3: HAProxy + wildcard TLS через lego/Regru).
Репозиторий: `clearml-hub`, ветка `master` (фаза 3 влита).
На момент написания последний docs-коммит не запушен: `git push origin master`.

Связанные документы:
- `docs/migration-runbook.md` — миграция со старого стека (§3–§5),
  HAProxy/домены/TLS/откат (§10);
- `docs/superpowers/plans/2026-12-20-phase3-haproxy-lego.md` — план фазы 3.

## 0. Два важных факта

1. **Bootstrap-заглушка перекрывает настоящий сертификат.** При двух
   сертификатах с совпадающими SAN HAProxy отдаёт `_bootstrap.pem`
   (экспериментально проверено). После первого успешного `make cert`
   заглушку ОБЯЗАТЕЛЬНО удалить (шаг 7.3).
2. **Ofelia запускает уже созданный контейнер `clearml-lego`**
   (`docker start`, не пересоздание). Env фиксируется при создании
   контейнера: после любой смены `REGRU_*`/`LEGO_*` в `.env` —
   `docker compose up -d lego`.

## 1. Требования к VPS

- Ubuntu 22.04/24.04 (или аналог с docker);
- RAM: минимум 4 ГБ, рекомендуется 8 ГБ (elasticsearch + mongo тяжёлые);
- диск: от 30 ГБ SSD;
- входящие 80/443 открыты; исходящий интернет (ACME, API Regru,
  DNS-резолверы 8.8.8.8:53 и 1.1.1.1:53).

## 2. DNS и firewall

A-записи (при необходимости AAAA) в зоне `lenowmain.ru` → публичный IP VPS:

| Домен | Назначение |
|---|---|
| `clearml.lenowmain.ru` | UI + API + /files |
| `s3-web.clearml.lenowmain.ru` | консоль RustFS (S3-артефакты) |
| `lb.clearml.lenowmain.ru` | stats HAProxy (basic-auth из `.env`) |

Для выпуска сертификата (DNS-01) A-записи не обязательны — Regru управляет
зоной через API. Firewall: открыть 80/443.

## 3. Подготовка VPS

```bash
# Docker (+ compose plugin) и git
curl -fsSL https://get.docker.com | sh
sudo apt-get install -y git

# conda: нужна для make haproxy-cfg (jinja2) и smoke-cold (bcrypt)
wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh
bash Miniconda3-latest-Linux-x86_64.sh -b -p $HOME/miniconda3
$HOME/miniconda3/bin/conda create -n clearml-tools python=3.12 -y
$HOME/miniconda3/bin/conda run -n clearml-tools pip install jinja2 bcrypt
# добавить $HOME/miniconda3/bin в PATH (и открыть новую сессию)
```

## 4. Репозиторий

```bash
git clone git@github.com:mlOps-labs-ngtu/clearml-hub.git
cd clearml-hub   # clone по умолчанию даёт master (фаза 3 влита)
```

## 5. Конфигурация

```bash
make env            # .env: случайные секреты; BASE_URL по умолчанию
                    # https://clearml.lenowmain.ru
nano .env           # заполнить: LEGO_EMAIL, REGRU_USERNAME, REGRU_PASSWORD
make haproxy-cfg    # haproxy/haproxy.cfg из .env (Jinja + openssl passwd -6)
make service-creds  # свои креды __fileserver__: clearml/config/secure.conf
                    # + запись значений в .env
chmod 600 .env clearml/config/secure.conf
```

`clearml/config/apiserver.conf` (fixed_users с bcrypt-хэшами) в git не
попадает — перенести безопасно с текущего сервера:

```bash
scp clearml-hub/clearml/config/apiserver.conf user@VPS:clearml-hub/clearml/config/
chmod 600 clearml/config/apiserver.conf
```

Без этого файла apiserver поднимется, но авторизация будет открытой
(регистрация без лимитов) — для боевого VPS не годится.

Конфиг `nginx/clearml.conf.template` уже в репозитории — копировать не нужно.

## 6. Старт

```bash
make bootstrap-certs   # однодневная self-signed заглушка (нужна, чтобы
                       # HAProxy стартовал до выпуска настоящего сертификата)
docker compose up -d
docker compose ps      # все сервисы Up; clearml-lego будет Exited —
                       # это норма до первого make cert
```

## 7. Сертификат Let's Encrypt (после готовности DNS и Regru-кредов)

### 7.1. Выпуск

```bash
make cert
# в выводе ожидаемо: '[deploy-haproxy] HAProxy reload (Success=1) -> OK!'
```

### 7.2. Контроль

```bash
docker run --rm -v clearml-hub_haproxy_certs:/c alpine ls -la /c
# ожидаемо: _bootstrap.pem + clearml.lenowmain.ru.pem
```

### 7.3. Удаление bootstrap-заглушки (ОБЯЗАТЕЛЬНО)

```bash
docker run --rm -v clearml-hub_haproxy_certs:/c alpine rm -f /c/_bootstrap.pem
docker compose restart haproxy
```

Контроль, что отдаётся настоящий сертификат (subject — Let's Encrypt,
НЕ `bootstrap.invalid`):

```bash
echo | openssl s_client -connect clearml.lenowmain.ru:443 -servername clearml.lenowmain.ru 2>/dev/null \
  | openssl x509 -noout -subject -dates
```

Повторный `make bootstrap-certs` заглушку не вернёт (идемпотентен:
пропускает, если в томе уже есть .pem).

## 8. Smoke-проверки

```bash
STACK="docker compose" SMOKE_BASE_URL=https://clearml.lenowmain.ru make smoke
STACK="docker compose" SMOKE_BASE_URL=https://clearml.lenowmain.ru make smoke-cold
```

Внимание: дефолты скриптов указывают на мёртвый `localhost:8443`
(порт снят на cutover) — всегда передавать `SMOKE_BASE_URL`.
Скрипты используют curl без `-k`: работают только с выпущенным
сертификатом (не с bootstrap-заглушкой).

## 9. Продление сертификата

- Автоматика: ofelia каждые 12 ч (`@every 12h`) делает `docker start`
  контейнера `clearml-lego`; lego продлевает сертификат, когда до
  истечения ≤ 30 дней (`RENEW_DAYS`), иначе — просто проверка.
- Вручную: `make cert` (идемпотентно).
- Маркер успешного продления (том `lego_data`):

```bash
docker run --rm -v clearml-hub_lego_data:/d alpine cat /d/.last-success
```

- После смены `REGRU_*`/`LEGO_*` в `.env`: `docker compose up -d lego`
  (пересоздать контейнер с новым env).
- Если контейнер `clearml-lego` отсутствует (например, после
  `docker compose down`), джоба ofelia падает с «no such container» —
  достаточно `docker compose up -d`.

## 10. Перенос данных со старого сервера (опционально)

Полная процедура — в `docs/migration-runbook.md` §3–§5. Коротко:

```bash
# дамп mongo на старом сервере (до остановки стека):
docker compose exec -T mongo mongodump --archive --gzip \
  -u root -p "$MONGO_ROOT_PASSWORD" --authenticationDatabase admin \
  > clearml.archive.gz

# на VPS: остановить apiserver и webserver, залить архив и восстановить:
docker compose exec -T mongo mongorestore --archive --gzip --drop \
  -u root -p "$MONGO_ROOT_PASSWORD" --authenticationDatabase admin < clearml.archive.gz
docker compose up -d apiserver webserver

# артефакты (в RustFS/S3): mc mirror со старого S3-хранилища на новое (runbook §5)
```

Если развёртывание «начисто» — данные не переносятся; достаточно
`apiserver.conf` с пользователями (шаг 5).

## 11. Агентские проекты

`gpu-agent.docker-compose.yaml` и `service-agent.docker-compose.yaml` —
отдельные compose-проекты (запускаются на машинах с агентами). В их `.env`:

- `CLEARML_API_HOST=https://clearml.lenowmain.ru`;
- креды сервисного пользователя — из UI ClearML (Settings);
- `CLEARML_HUB_NETWORK` должен совпадать с сетью основного стека
  (по умолчанию `clearml-hub_backend`) — только для сервисного агента
  на том же хосте.

## 12. Замечания и откат

- Секреты (`.env`, `clearml/config/`) — chmod 600, никогда не коммитить
  (уже в `.gitignore`).
- Если elasticsearch не стартует: `sudo sysctl -w vm.max_map_count=262144`
  (и закрепить в `/etc/sysctl.d/`).
- Откат фазы 3 (вернуть прямой доступ к webserver): runbook §10.4 —
  вернуть в `docker-compose.yaml` у сервиса `webserver` блок
  `ports: - "8443:80"` и `docker compose up -d webserver`.
- Бэклог (не мешает развёртыванию): пины тегов `rustfs:latest` и
  `mcuadros/ofelia:latest`; stale-DNS nginx webserver (после recreate
  s3-gateway по-прежнему обязателен `make webserver-restart`);
  defaults `SMOKE_BASE_URL` в smoke-скриптах; `ofelia.notify` для
  уведомлений о failed-продлениях.
