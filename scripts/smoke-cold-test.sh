#!/usr/bin/env bash
# Cold-token проверка: валидация НЕЗАКЭШИРОВАННОГО токена через apiserver.
#
# Что проверяет: s3-gateway при промахе redis-кэша обязан подписать запрос
# auth.validate_token СЕРВИСНЫМИ кредами (__fileserver__) и получить от
# apiserver подтверждение. Это путь, который обычный smoke не трогает:
# apiserver при старте делает FLUSHDB redis — все токены становятся "холодными".
#
# Механика:
#   1. во временного фикс-юзера (bcrypt-хэш, случайный пароль) дописываем
#      запись в apiserver.conf и рестартуем apiserver (он синкает юзеров
#      и ФЛАШИТ redis -> полное холодное состояние);
#   2. логимся через POST /api/v1.3/auth.login (Basic auth) -> настоящий JWT;
#   3. убеждаемся, что ключ token_<sha256> в redis ОТСУТСТВУЕТ (холод),
#      затем GET /files/ с этим токеном -> ожидаем 200 OK;
#   4. ключ token_<sha256> ПОЯВИЛСЯ в redis — доказательство, что шлюз прошёл
#      путь validate_token (а не просто нашёл запись в кэше);
#   5. негативный контроль: мусорный токен -> 401;
#   6. уборка: apiserver.conf восстановлен из бэкапа, apiserver перезапущен,
#      юзер удалён из mongo (delete_missing_autocreated_users).
#
# Зависимости: conda env с bcrypt (по умолчанию "clearml-tools"):
#   conda create -n clearml-tools python=3.12 && conda run -n clearml-tools pip install bcrypt
#
# Запуск из корня репозитория:  bash scripts/smoke-cold-test.sh
# Переопределение: STACK (как в smoke-test.sh), SMOKE_BASE_URL, APISERVER_CONF,
# BCRYPT_CONDA_ENV. При любом провале — nonzero exit; уборка по trap.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

STACK="${STACK:-docker compose}"
BASE="${SMOKE_BASE_URL:-http://localhost:8443}"
CONF="${APISERVER_CONF:-clearml/config/apiserver.conf}"
BCRYPT_CONDA_ENV="${BCRYPT_CONDA_ENV:-clearml-tools}"

TESTUSER="smoke-cold-$$"
TESTNAME="Smoke Cold $$"
CHECKS=0
USER_ADDED=0
TOKEN=""
TOKEN_KEY=""
CONF_BAK=""

TMP_BODY=/tmp/s3gw_cold_body

cleanup() {
  restore_conf
  rm -f "$TMP_BODY"
  # если упали между вставкой юзера и явной уборкой — вернули конфиг и
  # перезапустили apiserver, чтобы временный юзер выпал из mongo
  if [[ "$USER_ADDED" == "1" ]]; then
    ${STACK} restart apiserver >/dev/null 2>&1 || true
  fi
  [[ -n "$TOKEN_KEY" ]] && \
    ${STACK} exec -T redis redis-cli DEL "${TOKEN_KEY}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

restore_conf() {
  if [[ -n "$CONF_BAK" && -f "$CONF_BAK" ]]; then
    cp -f "$CONF_BAK" "$CONF"
    rm -f "$CONF_BAK"
    CONF_BAK=""
  fi
}

pass() {
  CHECKS=$((CHECKS + 1))
  echo "PASS: $1"
}

fail() {
  echo "FAIL: $1" >&2
  exit 1
}

redis_exists() {
  local out
  out=$(${STACK} exec -T redis redis-cli EXISTS "$1" 2>/dev/null) || echo "ERR"
  echo "$out"
}

mongo_user_count() {
  ${STACK} exec -T mongo mongosh --quiet --eval \
    "db.getSiblingDB('auth').user.countDocuments({name: '${TESTNAME}'})" 2>/dev/null || echo "ERR"
}

# 0. предварительные проверки
[[ -f "$CONF" ]] || fail "apiserver.conf not found: $CONF (APISERVER_CONF=?)"
conda run -n "$BCRYPT_CONDA_ENV" python -c "import bcrypt" >/dev/null 2>&1 \
  || fail "conda env '${BCRYPT_CONDA_ENV}' with bcrypt not available (см. шапку скрипта)"
auth_enabled=$(${STACK} exec -T s3-gateway printenv S3GW_AUTH_ENABLED 2>/dev/null || echo "true")
[[ "$auth_enabled" == "true" ]] \
  || fail "S3GW_AUTH_ENABLED != true — cold-путь не исполняется, проверять нечего"

echo "--- preconditions OK (stack up, conda bcrypt ok, s3gw auth enabled)"
echo "--- creating temporary fixed user ${TESTUSER}"

# 1. случайный пароль + bcrypt-хэш
# (dd вместо непрерывного /dev/urandom: head закрывает pipe раньше -> SIGPIPE
#  -> pipefail убил бы скрипт; || true как страховка)
PASS=$(dd if=/dev/urandom bs=512 count=1 2>/dev/null | tr -dc 'A-Za-z0-9' | head -c 20 || true)
HASH=$(conda run -n "$BCRYPT_CONDA_ENV" env SMOKE_PASS="$PASS" python -c \
  'import bcrypt, base64, os; print(base64.b64encode(bcrypt.hashpw(os.environ["SMOKE_PASS"].encode(), bcrypt.gensalt(rounds=10))).decode())') \
  || fail "bcrypt hash generation failed"

# 2. бэкап конфига и вставка юзера сразу после "users: [" (валидно при любом
#    текущем содержимом массива; пустой users: [] не поддерживается)
CONF_BAK=$(mktemp /tmp/apiserver.conf.XXXXXX)
cp "$CONF" "$CONF_BAK"
python3 - "$CONF" "$TESTUSER" "$HASH" "$TESTNAME" <<'PYEOF' || fail "apiserver.conf patch failed"
import re, sys
path, username, password, name = sys.argv[1:5]
src = open(path).read()
block = (
    "            {\n"
    f'                username: "{username}"\n'
    f'                password: "{password}"\n'
    f'                name: "{name}"\n'
    "            },\n"
)
new, n = re.subn(r"(users:\s*\[\n)", r"\1" + block, src, count=1)
if n != 1:
    sys.exit("no 'users: [' block found")
open(path, "w").write(new)
PYEOF
USER_ADDED=1
pass "temporary user inserted into apiserver.conf"

# 3. рестарт apiserver: синк юзера в mongo + FLUSHDB redis (холод)
echo "--- restarting apiserver (sync fixed users + FLUSHDB redis)"
${STACK} restart apiserver >/dev/null
for i in $(seq 1 90); do
  cnt=$(mongo_user_count)
  [[ "$cnt" == "1" ]] && break
  [[ "$i" == "90" ]] && fail "temp user not synced to mongo within 90s (count=${cnt})"
  sleep 1
done
pass "temporary user synced to mongo"

# 4. логин: настоящий JWT (Basic auth; nginx проксирует /api на apiserver —
#    restart, не recreate, поэтому IP тот же и stale-DNS не мешает)
echo "--- logging in as ${TESTUSER}"
CRED=$(printf '%s' "${TESTUSER}:${PASS}" | base64 -w0)
TOKEN=""
for i in $(seq 1 60); do
  resp=$(curl -sS -X POST "${BASE}/api/v1.3/auth.login" \
    -H "Authorization: Basic ${CRED}" -H 'Content-Type: application/json' \
    -d '{}' 2>/dev/null) || true
  TOKEN=$(printf '%s' "$resp" | python3 -c \
    'import sys, json
try: print(json.load(sys.stdin)["data"]["token"])
except Exception: pass' 2>/dev/null) || true
  [[ -n "$TOKEN" ]] && break
  sleep 1
  [[ "$i" == "60" ]] && { echo "----- last response -----" >&2; printf '%s\n' "$resp" >&2; fail "login failed within 60s"; }
done
pass "login ok (JWT obtained, ${#TOKEN} chars)"

# 5. холод: ключ кэша шлюза для нашего токена НЕ лежит в redis.
#    (auth.py: ключ = "token_" + (sha256hex если len>256 иначе токен))
TOKEN_HASH=$(printf '%s' "$TOKEN" | sha256sum | cut -d' ' -f1)
TOKEN_KEY="token_${TOKEN_HASH}"
[[ "$(redis_exists "$TOKEN_KEY")" == "0" ]] \
  || fail "token already cached in redis (${TOKEN_KEY}) — не холодный сценарий"
pass "token is cold (no cache key in redis)"

# 6. основной тест: запрос через шлюз с холодным токеном -> 200 OK
code=$(curl -sS -o "$TMP_BODY" -w '%{http_code}' \
  -H "Authorization: Bearer ${TOKEN}" "${BASE}/files/" 2>/dev/null) || true
[[ "$code" == "200" ]] || { cat "$TMP_BODY" >&2 || true; fail "cold-token GET /files/ (expected 200, got ${code})"; }
[[ "$(cat "$TMP_BODY")" == "OK" ]] || fail "cold-token GET /files/ body != OK"
pass "cold-token request through gateway (HTTP 200, body OK)"

# 7. доказательство cold-пути: шлюз закэшировал результат validate_token
[[ "$(redis_exists "$TOKEN_KEY")" == "1" ]] \
  || fail "cache key not created after request — validate_token path not exercised?"
pass "validate_token path proven (cache key created by gateway)"

# 8. негативный контроль: мусорный токен -> 401
code=$(curl -sS -o /dev/null -w '%{http_code}' \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.GARBAGE.SIGNATURE" \
  "${BASE}/files/" 2>/dev/null) || true
[[ "$code" == "401" ]] || fail "garbage token (expected 401, got ${code})"
pass "negative control (garbage token -> 401)"

# 9. уборка: восстановили конфиг, перезапущен apiserver, юзер выпал из mongo
restore_conf
${STACK} restart apiserver >/dev/null
for i in $(seq 1 90); do
  cnt=$(mongo_user_count)
  [[ "$cnt" == "0" ]] && break
  [[ "$i" == "90" ]] && fail "temp user not removed from mongo within 90s (count=${cnt})"
  sleep 1
done
USER_ADDED=0
pass "cleanup (apiserver.conf restored, temp user removed from mongo)"

echo
echo "ALL COLD-TOKEN CHECKS PASSED (${CHECKS} checks)"