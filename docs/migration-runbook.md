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

## 2. Извлечение сервисных кредов fileserver

> **ВАЖНО: этот раздел выполняется ДО §3 «Остановка стека».**
> Креды нужны s3-gateway, чтобы валидировать «холодные» токены через
> apiserver (помимо redis-кэша).

Выполнять, если на хосте был **рабочий старый стек с auth**
(fileserver проверял токены через apiserver).

**Как это устроено в ClearML 2.4.0 OSS** (проверено по исходникам и живому
контейнеру): сервисный кред `__fileserver__` — **статическая константа образа**,
лежит в `/opt/clearml/apiserver/config/default/secure.conf` внутри контейнера
apiserver и **одинакова во всех инсталляциях** одной версии (секции
`credentials.fileserver.user_key/user_secret`). Отдельный `server.conf`,
генерируемый apiserver'ом, в 2.4.0 **не создаётся**; при старте apiserver
сидирует эти креды в mongo (`auth.user`, документ `__fileserver__`).

**Основной путь** — из работающего контейнера apiserver (локально или на боевом
хосте, версия 2.4.0):

```bash
docker compose exec -T apiserver \
  sh -c "sed -n '/fileserver {/,/}/p' /opt/clearml/apiserver/config/default/secure.conf"
```

Ожидание: блок вида

```hocon
fileserver {
    role: "system"
    user_key: "<KEY>"
    user_secret: "<SECRET>"
}
```

Если на боевом хосте стоит **старая версия** с сгенерированным
`clearml/config/server.conf` — креды также можно взять оттуда (секция
`fileserver`, поля `service_key`/`service_secret`), либо так же проверить
дефолтный `secure.conf` образа. Значения почти наверняка совпадут с
статическими константами OSS-образа.

**Контрольная проверка** (показывает фактически действующие креды, учтены
возможные оверрайды):

```bash
docker compose exec -T mongo mongosh --quiet --eval \
  'db.getSiblingDB("auth").user.findOne({_id: "__fileserver__"}, {credentials: 1})'
```

Подставьте значения в `.env`:

```env
CLEARML_FILESERVER_SERVICE_KEY=<KEY>
CLEARML_FILESERVER_SERVICE_SECRET=<SECRET>
```

Ожидание: `.env` содержит непустые `CLEARML_FILESERVER_SERVICE_KEY` и
`CLEARML_FILESERVER_SERVICE_SECRET`.

⚠️ Замечание по безопасности: эти креды — публичные константы открытого
образа, а не индивидуальные секреты вашей инсталляции. Их утечка не даёт
доступа к файлам: s3-gateway использует их только для подписи запросов
`auth.validate_token` к apiserver.

**Если кредлы так и не найдены** (нестандартная сборка/версия) — зафиксруйте
осознанный выбор:

- прописать свои креды через `secure.conf`-оверрайд в `/opt/clearml/config`
  (тогда apiserver засидирует их в mongo — перезапустите apiserver),
  **либо**
- `S3GW_AUTH_ENABLED=false` как временная мера.
  **Риск-профиль**: файлы становятся доступны **без токена** всем, кто видит
  URL. Использовать только на доверенном контуре и как можно скорее заменить.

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

### 4.1. `server.conf` — мигрировать НЕ нужно (и не стоит)

В ClearML 2.4.0 apiserver **не генерирует** `server.conf`, а сервисные
креды `__fileserver__` — статические константы образа (см. раздел 2): при
первом старте с **любым**, в том числе пустым, томом `clearml_config` apiserver
засидирует те же самые креды. Специально «сохранить креды» переносом конфига
не требуется.

Более того, **не копируйте** старый `clearml/config/server.conf` (если он
остался от предыдущей версии) в том `clearml_config`: apiserver 2.4.0
мержит файлы из `/opt/clearml/config` поверх дефолтов образа, и чужой устаревший
конфиг только добавит риск рассогласования.

**Контрольная проверка после первого старта** (действующие креды):

```bash
docker compose exec -T mongo mongosh --quiet --eval \
  'db.getSiblingDB("auth").user.findOne({_id: "__fileserver__"}, {credentials: 1})'
```

Совпадает с тем, что записано в `.env` (`CLEARML_FILESERVER_SERVICE_KEY/SECRET`)?
Если нет — обновите `.env` по факту из этой команды и перепрогоните
smoke-тест (раздел 6).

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

1. Откройте UI: `http://<CLEARML_HOST_IP>:8443` (значение из `.env`).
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

*Секреты (`RUSTFS_ACCESS_KEY`, `RUSTFS_SECRET_KEY`,
`CLEARML_FILESERVER_SERVICE_KEY/SECRET`, пароли mongo-express) живут только в
`.env` на боевом хосте. В ранбук и репозиторий они не вписываются.*
