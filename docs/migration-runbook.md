# Ранбук миграции данных на именованные тома + RustFS

Пошаговая процедура переключения **боевого хоста** со старого стека
(bind mounts `./clearml/data/*` + контейнер `fileserver`) на новый
(именованные тома + `rustfs` + `s3-gateway` с alias `fileserver`).

Документ для человека на боевом хосте: команды копируемые, после каждого шага
указано, что должно получиться. Секреты в команды **не вписывать открытым
текстом в репозиторий** — использовать только `.env` и плейсхолдеры.

## Замечание по именованию томов (прочитать до начала!)

Docker Compose v2 создаёт тома с префиксом имени проекта: `<проект>_<том>`,
где имя проекта = **имя каталога репозитория** (если не задано
`COMPOSE_PROJECT_NAME`). Ниже в командах используется заглушка `<проект>`
(например, для каталога `clearml-hub` — `clearml-hub`).

**Перед началом проверьте фактические имена томов на боевом хосте:**

```bash
docker volume ls | grep <проект>
```

Ожидание: список томов вида `<проект>_mongo_db`, `<проект>_mongo_config`,
`<проект>_redis_data`, `<проект>_elastic_data`, `<проект>_elastic_logs`,
`<проект>_clearml_logs`, `<проект>_clearml_config`, `<проект>_rustfs_data`.
Подставьте реальные имена вместо `<проект>` во всех командах ниже.

---

## 1. Предусловия

- На хосте версия compose с фазами 1–2: именованные тома, `rustfs` +
  `s3-gateway` (alias `fileserver`), `scripts/smoke-test.sh`. Проверка:
  в `docker-compose.yaml` есть секция `volumes:` с `mongo_db`…`rustfs_data`,
  а сервиса `fileserver:` (образ) больше нет.
- **.env заполнен** (копия `example.env` со своими значениями):
  `RUSTFS_ACCESS_KEY`, `RUSTFS_SECRET_KEY`, `S3GW_S3_BUCKET`,
  `S3GW_AUTH_ENABLED`, `CLEARML_FILESERVER_SERVICE_KEY/SECRET` (см. раздел 2 —
  извлечение кредов выполняется **до остановки** старого стека).
- **Место на диске** под копию старых данных (если решаете мигрировать, а не
  «начисто»): оцените размер `./clearml/data` (`du -sh ./clearml/data`) —
  под БД, артефакты и временные контейнеры нужно ≥ 2× этот объём, если
  делаете резервную копию каталогов.
- **Время простоя**: весь даунтайм = остановка старого стека + миграция +
  старт нового + проверка. Заложите окно; миграция mongo/elasticsearch
  может занять минуты–десятки минут в зависимости от объёма.
- Сделайте резервную копию старых каталогов данных (рекомендуется):

  ```bash
  cp -a ./clearml/data ./clearml/data.backup-$(date +%F)
  ```

  Ожидание: каталог `./clearml/data.backup-*` создан, ошибки нет.

---

## 2. Сервисные креды fileserver — сгенерировать свои (ВЫПОЛНИТЬ ДО §3)

> **ВАЖНО: этот раздел выполняется ДО §3 «Остановка стека»** (шаг дешёвый,
> порядок надёжнее). Креды нужны s3-gateway, чтобы валидировать «холодные»
> токены через apiserver (помимо redis-кэша).

**Контекст.** По умолчанию сервисный кред `__fileserver__` — **статическая
константа образа** (`/opt/clearml/apiserver/config/default/secure.conf`),
одинаковая во всех OSS-инсталляциях; apiserver сидирует её в mongo
(`auth.user`, документ `__fileserver__`) при каждом старте. Публичность такой
пары ключ/secret позволяет любому использовать ваш apiserver для проверки
(угадывания) токенов. Поэтому мы **генерируем свою пару** и переопределяем
дефолт через `secure.conf`, смонтированный в apiserver.

**Механика оверрайда** (проверено по исходникам `apiserver/config/basic.py`):

- apiserver мержит все `*.conf` из `/opt/clearml/config` поверх дефолтов
  образа; каждый файл ложится в конфиг **под ключом имени файла**
  (`secure.conf` → ключ `secure`);
- поэтому содержимое `secure.conf` пишется **без обёртки `secure { }`** —
  иначе получится `secure.secure.*` и оверрайд молча не сработает;
- при старте apiserver безусловно перезаписывает креды `__fileserver__`
  в mongo из эффективного конфига.

**Шаг 1.** Сгенерировать пару и файлы (локально или на новом хосте):

```bash
make service-creds          # -> clearml/config/secure.conf (chmod 600) + .env
```

Вручную то же самое: сгенерировать случайные `user_key` (≥32 символа
`[A-Za-z0-9]`) и `user_secret` (≥64), записать в `clearml/config/secure.conf`:

```hocon
credentials {
    fileserver {
        user_key: "<KEY>"
        user_secret: "<SECRET>"
    }
}
```

и продублировать значения в `.env`:

```env
CLEARML_FILESERVER_SERVICE_KEY=<KEY>
CLEARML_FILESERVER_SERVICE_SECRET=<SECRET>
```

**Шаг 2.** Проверить, что apiserver засидировал наши креды в mongo
(после первого старта с новым `secure.conf`):

```bash
docker compose exec -T mongo mongosh --quiet --eval \
  'db.getSiblingDB("auth").user.findOne({_id: "__fileserver__"}, {credentials: 1})'
```

Ожидание: `key`/`secret` совпадают с `.env`. ⚠️ Если в mongo остались
дефолтные константы образа — значит `secure.conf` не подхватился
(чаще всего: обёртка `secure { }`, битый HOCON, контейнер не пересоздан) —
исправьте и перезапустите apiserver.

⚠️ Оба файла (`clearml/config/secure.conf`, `.env`) — секреты, в git не
попадают (`clearml/` и `.env` в `.gitignore`).

---

## 3. Остановка стека

Выполняется **после** §2 (креды уже извлечены).

```bash
docker compose down
```

**БЕЗ `-v`!** `-v` удалил бы именованные тома (они могут уже содержать что-то).

Ожидание: контейнеры старого стека остановлены и удалены, сеть
`<проект>_backend`/`<проект>_frontend` удалена. Проверка:
`docker compose ps` — пусто. Данные bind mounts на диске **не тронуты**.

---

## 4. Миграция БД (или выбор «начисто»)

Выберите одно из двух:

- **«начисто»** — шаг 4 пропускается целиком (данные mongo/redis/elasticsearch
  НЕ переносятся; сервер стартует пустым). Тогда раздел 2 повторять не нужно,
  но исторические задачи/эксперименты исчезнут из UI.
- **миграция** — для каждого тома скопируйте старые bind-данные в том
  временным контейнером. Абсолютные пути обязательны (`/abs/path` —
  путь до каталога `clearml/data` на хосте):

```bash
# mongo: данные
docker run --rm -v /abs/path/clearml/data/mongo_4/db:/src:ro -v <проект>_mongo_db:/dst alpine sh -c "cp -a /src/. /dst/"
# mongo: configdb
docker run --rm -v /abs/path/clearml/data/mongo_4/configdb:/src:ro -v <проект>_mongo_config:/dst alpine sh -c "cp -a /src/. /dst/"
# redis
docker run --rm -v /abs/path/clearml/data/redis:/src:ro -v <проект>_redis_data:/dst alpine sh -c "cp -a /src/. /dst/"
# elasticsearch
docker run --rm -v /abs/path/clearml/data/elastic_7:/src:ro -v <проект>_elastic_data:/dst alpine sh -c "cp -a /src/. /dst/"
```

Ожидание: каждая команда завершилась без ошибок, вывод пустой.

**После копирования elasticsearch — обязательно смените владельца**
(elasticsearch требует uid 1000):

```bash
docker run --rm -v <проект>_elastic_data:/data alpine chown -R 1000:0 /data
```

Ожидание: команда завершилась без ошибок.

### 4.1. `server.conf` со старого стека — мигрировать НЕ нужно (и не стоит)

В ClearML 2.4.0 apiserver **не генерирует** `server.conf`. Сервисные креды
`__fileserver__` берутся из эффективного конфига (дефолты образа, переопределённые
нашим `clearml/config/secure.conf` — см. раздел 2) и засидируются в mongo при
каждом старте apiserver. Старые креды прода после миграции терять не страшно:
связь s3-gateway ↔ apiserver мы пересоздаём своими кредами.

Более того, **не копируйте** старый `clearml/config/server.conf` в том
`clearml_config`: apiserver 2.4.0 мержит файлы из `/opt/clearml/config`
поверх дефолтов образа, и чужой устаревший конфиг только добавит риск
рассогласования.

**Контрольная проверка после первого старта** (действующие креды):

```bash
docker compose exec -T mongo mongosh --quiet --eval \
  'db.getSiblingDB("auth").user.findOne({_id: "__fileserver__"}, {credentials: 1})'
```

Совпадает с тем, что записано в `.env` (`CLEARML_FILESERVER_SERVICE_KEY/SECRET`)?
Если нет — обновите `.env` по факту из этой команды, перезапустите apiserver
и перепрогоните smoke-тест (раздел 6).

### 4.2. Про `apiserver.conf` — ничего мигрировать не нужно

На боевом хосте `apiserver.conf` — это **файл** `./clearml/config/apiserver.conf`
с bcrypt-хэшами (редактируемый секрет). Новый compose монтирует его **файловым
биндом `:ro` поверх тома `clearml_config`** — файл остаётся на хосте как есть,
в том ничего копировать для него не нужно.

**Важно**: если вы мигрируете весь каталог `./clearml/config` в том целиком
(или копируете в него всё подряд) — убедитесь, что `apiserver.conf`
**НЕ перезаписывается и НЕ удаляется** биндом. Бинд `:ro` на конкретный файл
**приоритетнее** содержимого тома: контейнер всегда видит именно хостовый
`./clearml/config/apiserver.conf`, а не то, что попало в том. Не кладите в
том «свою» копию `apiserver.conf` — она будет затенена и только запутает.

---

## 5. Миграция артефактов fileserver (опционально)

Решение принимает владелец данных: **перенести** артефакты в RustFS или
**начисто** (пропустить шаг — старые файлы останутся на диске, но UI их
не увидит).

Если переносим — поднимите **только rustfs**:

```bash
docker compose up -d rustfs
```

Ожидание: контейнер `rustfs` запущен (`docker compose ps rustfs` — Up).

Затем через временный контейнер `minio/mc` в сети backend:

```bash
docker run --rm --network <проект>_backend \
  -e MC_HOST_local="http://${RUSTFS_ACCESS_KEY}:${RUSTFS_SECRET_KEY}@rustfs:9000" \
  -v /abs/path/clearml/data/fileserver:/src:ro \
  minio/mc mc mirror --overwrite /src local/clearml
```

(`clearml` — значение `S3GW_S3_BUCKET` из `.env`; креды подставляются из
окружения вашего шелла — перед командой выполните, например,
`set -a; source .env; set +a`, не печатая их.)

Ожидание: `mc mirror` прошёл без ошибок, в конце видно список скопированных
объектов.

**Проверка количества**:

```bash
docker run --rm --network <проект>_backend \
  -e MC_HOST_local="http://${RUSTFS_ACCESS_KEY}:${RUSTFS_SECRET_KEY}@rustfs:9000" \
  minio/mc mc ls --recursive local/clearml | wc -l
```

против

```bash
find clearml/data/fileserver -type f | wc -l
```

Ожидание: числа совпадают (или расхождение объяснимо — например, файлы
скрытые/нулевой длины; при заметном расхождении повторите `mc mirror
--overwrite`).

---

## 6. Старт нового стека

```bash
docker compose up -d --build
```

Ожидание: все контейнеры (apiserver, webserver, mongo, redis, elasticsearch,
rustfs, s3-gateway, async_delete, agent-services, mongo-express) созданы и
стартуют; первый запуск собирается образ `s3-gateway`.

**Сразу после — перезапустите webserver:**

```bash
docker compose restart webserver
```

Зачем: nginx (webserver) **кэширует IP-адреса апстримов при старте**
(stale-DNS). После recreate контейнеров у `s3-gateway`/`rustfs` новые IP, а
в кэше nginx — старый → **404/502 на `/files/*`**. Перезапуск webserver
перечитывает DNS. (Полноценный фикс — `resolver` + переменная в
`proxy_pass` — вне scope фазы 2: шаблон stock-образа.)

Проверка статуса:

```bash
docker compose ps
```

Ожидание: все сервисы в состоянии `Up`/`running` (unhealthy допускается
переходным для elasticsearch в первые минуты), нет `Restarting`/`Exited`.

Smoke-тест (nginx → gateway → rustfs, 8 проверок). По умолчанию скрипт
берёт `example.env` — на боевом хосте явно укажите свой `.env`:

```bash
STACK="docker compose --env-file .env" bash scripts/smoke-test.sh
```

Ожидание в конце: `ALL SMOKE CHECKS PASSED (8 checks)`. При провале —
 nonzero exit и сообщение FAIL: проверьте `docker compose logs s3-gateway
rustfs webserver`, креды в `.env`, и что шаг «restart webserver» выполнен.

Проверка Before/After — что compose больше НЕ ссылается на старые bind mounts
данных (выполняется из корня репозитория с актуальным `.env`):

```bash
docker compose config | grep -c '\./clearml/data'
```

Ожидание: **0** (единственное исключение — если вы сознательно оставили
какой-то bind на `./clearml/data`; в целевом compose таких быть не должно).

---

## 7. Проверка приложения

1. Откройте UI: `https://clearml.lenowmain.ru` (после фазы 3; см. §10).
   Ожидание: страница входа открывается.
2. Войдите. Если БД мигрировали — список задач/экспериментов/проектов на
   месте, пользователи и креды старые.
3. Откройте любую задачу → вкладка Artifacts/Log: если мигрировали
   артефакты (раздел 5) — файлы скачиваются и просматриваются; если «начисто» —
   список артефактов пуст (ожидаемо).
4. Заново зарегистрируйте/проверьте одного агента: логирование метрики и
   загрузка output-артефакта проходят (путь через `/files/*`).

Ожидание: всё работает; в `docker compose logs apiserver s3-gateway` нет
сыпьющихся ошибок (401 на `/files/*` от старых агентов с невалидными токенами
— допустимо, если не мигрировали redis-сессии осознанно).

---

## 8. Откат

Старые bind-данные `./clearml/data` **НЕ удалять до полной проверки** —
они и есть ваш откат.

Откат = вернуть старый compose и поднять старый стек:

```bash
git checkout <коммит-предыдущей-версии> -- docker-compose.yaml
docker compose up -d
```

(`<коммит-предыдущей-версии>` — до введения именованных томов, e.g.
`git log --oneline -- docker-compose.yaml` до Task 2/3.)

Ожидание: старый стек поднялся, fileserver снова читает `./clearml/data`
через bind mounts, UI и артефакты доступны как раньше. Именованные тома
и RustFS при откате не используются и не мешают (можно оставить, при
необходимости снести позже: `docker volume rm <проект>_rustfs_data` и т.д. —
**только после того, как убедились, что откат полон**).

---

## 9. После проверки

Только когда новый стек стабильно работает (несколько дней эксплуатации,
 smoke-тест зелёный, агенты и UI подтверждены):

- Заархивировать или удалить старые каталоги `./clearml/data` — **вручную,
  явно**, автоматически ничего не удаляется:

  ```bash
  # сначала посмотреть, что и сколько
  du -sh ./clearml/data ./clearml/data.backup-*
  # затем (осознанно) архивировать или удалить:
  # tar czf clearml-data-archiv-$(date +%F).tar.gz ./clearml/data
  # rm -rf ./clearml/data
  ```

- `./clearml/config/apiserver.conf` и остальные хостовые конфиги
  (`nginx/`, `agent-svc.conf`) НЕ трогать — они используются новым стеком.
- Удалить резервную копию `./clearml/data.backup-*` можно только после
  удаления/архивации `./clearml/data`.

---

## 10. HAProxy, домены, TLS (фаза 3)

> Для развёртывания на чистом VPS см. отдельную инструкцию
> `docs/vps-deployment.md`.

С фазы 3 единственная точка входа — **HAProxy** (порты 80/443). Webserver
8443 больше не публикует; TLS терминирует HAProxy, сертификат — wildcard
`*.clearml.lenowmain.ru` от Let's Encrypt (lego, DNS-01 через Regru),
продление — ofelia раз в 12 часов.

### 10.1. Домены и DNS (предусловие владельца)

| Домен | Назначение | Бэкенд |
|---|---|---|
| `clearml.lenowmain.ru` | UI + API + /files | webserver:80 |
| `s3-web.clearml.lenowmain.ru` | консоль RustFS (S3-артефакты) | rustfs:9001 |
| `lb.clearml.lenowmain.ru` | stats HAProxy (basic-auth, `HAPROXY_STATS_USER/PASS` из `.env`) | haproxy stats |

Для каждого поддомена нужна DNS A/AAAA-запись → публичный IP хоста и
открытый firewall на 80/443. До переключения DNS стек работает локально:
проверки через `curl --resolve <домен>:443:127.0.0.1 -k` (bootstrap-сертификат).

### 10.2. Первый запуск (порядок команд)

```bash
make env               # .env из example.env (случайные секреты, включая HAPROXY_STATS_PASS)
make haproxy-cfg       # haproxy/haproxy.cfg из .env (Jinja + openssl passwd -6)
make bootstrap-certs   # однодневная self-signed заглушка (чтобы HAProxy стартовал до release)
docker compose up -d
# заполнить в .env: LEGO_EMAIL, REGRU_USERNAME, REGRU_PASSWORD, затем:
docker compose up -d lego   # ПЕРЕСОЗДАТЬ контейнер clearml-lego с новыми креды!
                            # (ofelia-джоба запускает СУЩЕСТВУЮЩИЙ контейнер, env
                            #  freezing-ится при создании — см. 10.3)
make cert              # выпуск wildcard через DNS-01 (Regru); затем deploy-hook сам
                       # положит pem в том и сделает reload HAProxy (ожидать "Success=1")
docker run --rm -v clearml-hub_haproxy_certs:/c alpine ls -la /c
# ожидаемо: _bootstrap.pem + clearml.lenowmain.ru.pem; в выводе make cert — Success=1

# ВАЖНО: удалить bootstrap-заглушку ПОСЛЕ успешного выпуска. Экспериментально
# проверено: при двух сертификатах с совпадающими SAN HAProxy отдаёт _bootstrap.pem
# (сортируется раньше), т.е. заглушка перекрывает настоящий сертификат;
# к тому же она истекает через 1 день:
docker run --rm -v clearml-hub_haproxy_certs:/c alpine rm -f /c/_bootstrap.pem
docker compose restart haproxy
# контроль: subject отдаваемого сертификата должен быть Let's Encrypt, не bootstrap.invalid:
echo | openssl s_client -connect clearml.lenowmain.ru:443 -servername clearml.lenowmain.ru 2>/dev/null \
  | openssl x509 -noout -subject -dates

STACK="docker compose" SMOKE_BASE_URL=https://clearml.lenowmain.ru make smoke
```

Примечание: `scripts/smoke-test.sh` не пропускает проверку сертификата
(`curl` без `-k`) — smoke через https работает только с выпущенным
сертификатом; до этого — проверки вручную через `curl -k --resolve ...`.

### 10.3. Продление

- ofelia (сервис в том же compose) каждые 12 ч (`@every 12h`) выполняет
  `docker start` уже созданного контейнера `clearml-lego` (проверено по
  исходникам ofelia: job-run с `.container` и без `.image` = `docker start`,
  контейнер НЕ пересоздаётся и НЕ удаляется); lego продлевает сертификат,
  когда до истечения ≤ 30 дней (`RENEW_DAYS`), иначе — просто проверка.
- ВАЖНО: окружение контейнера фиксируется при его создании. После изменения
  `REGRU_*`/`LEGO_*` в `.env` контейнер нужно пересоздать:
  `docker compose up -d lego` (или `docker compose up -d --force-recreate lego`).
- Если контейнер `clearml-lego` отсутствует (например, после `docker compose
  down`), джоба ofelia падает с «No such container» — достаточно
  `docker compose up -d` (создаст контейнер) либо `make cert`.
- Вручную: `make cert` (идемпотентно: выпуск или продление + deploy-hook).
- Маркер успешного продления: том `lego_data`, файл `.last-success`:
  `docker run --rm -v clearml-hub_lego_data:/d alpine cat /d/.last-success`.
- После продления deploy-hook автоматически копирует новый pem в том
  `haproxy_certs` и делает reload HAProxy по мастер-сокету (без разрыва
  активных соединений).

### 10.4. Откат

Вернуть публикацию 8443 у webserver (в `docker-compose.yaml`, сервис
`webserver`):

```yaml
    ports:
      - "8443:80"
```

затем `docker compose up -d webserver`. Старый путь `http://<IP>:8443`
остаётся рабочим, пока порты не удалены (в течение переходного периода).

### 10.5. Известное ограничение (бэклог)

После recreate контейнеров s3-gateway apiserver/webserver могут кратковременно
отдавать stale-DNS (кэш nginx webserver из шаблона образа) —
`make webserver-restart` остаётся обязательным. Исправление шаблона — в бэклоге.

---

*Секреты (`RUSTFS_ACCESS_KEY`, `RUSTFS_SECRET_KEY`,
`CLEARML_FILESERVER_SERVICE_KEY/SECRET`, пароли mongo-express) живут только в
`.env` на боевом хосте. В ранбук и репозиторий они не вписываются.*
