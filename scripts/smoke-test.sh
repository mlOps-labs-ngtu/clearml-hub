#!/usr/bin/env bash
# End-to-end smoke-проверка nginx -> s3-gateway -> RustFS на ПОДНЯТОМ стеке.
# Стек должен быть запущен (Task 3: docker compose up -d); скрипт его НЕ поднимает
# и НЕ демонтирует. Креды не хардкодятся: exec-команды используют env контейнеров,
# для повторного up креды берутся из --env-file (STACK переопределяется снаружи).
#
# Запуск из корня репозитория:  bash scripts/smoke-test.sh
# Переопределение: STACK="docker compose" BASE по умолчанию ${SMOKE_BASE_URL:-http://localhost:8443}
# При любом провале — nonzero exit; в конце: ALL SMOKE CHECKS PASSED.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

STACK="${STACK:-docker compose --env-file example.env}"
BASE="${SMOKE_BASE_URL:-http://localhost:8443}"
# Bearer-значение; redis-ключ кэша в шлюзе = "token_" + токен (auth.py:
# key = f"token_{token}"), поэтому сеет token_token_smoke.
TOKEN="token_smoke"
TOKEN_KEY="token_${TOKEN}"
AUTH=(-H "Authorization: Bearer ${TOKEN}")
CHECKS=0

TMP_SRC=/tmp/s3gw_smoke.txt
TMP_BODY=/tmp/s3gw_smoke_body
TMP_HDRS=/tmp/s3gw_smoke_hdrs
TMP_RANGE=/tmp/s3gw_range.bin
TMP_RANGE_HDRS=/tmp/s3gw_smoke_range_hdrs

cleanup() {
  rm -f "${TMP_SRC}" "${TMP_BODY}" "${TMP_HDRS}" "${TMP_RANGE}" "${TMP_RANGE_HDRS}"
  # за собой убираем засеянный токен (стек НЕ демонтируем)
  ${STACK} exec -T redis redis-cli DEL "${TOKEN_KEY}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

pass() {
  CHECKS=$((CHECKS + 1))
  echo "PASS: $1"
}

fail() {
  echo "FAIL: $1" >&2
  exit 1
}

# check <name> <ожидаемый HTTP-статус> <curl args...>
# Тело и заголовки ответа — в ${TMP_BODY} / ${TMP_HDRS}. (Как в s3-gateway/scripts/integration-test.sh)
check() {
  local name=$1 expect=$2
  shift 2
  local code
  code=$(curl -sS -o "${TMP_BODY}" -D "${TMP_HDRS}" -w '%{http_code}' "$@" 2>/dev/null) || true
  if [[ "$code" != "$expect" ]]; then
    echo "----- response for [${name}] -----" >&2
    cat "${TMP_HDRS}" >&2 || true
    cat "${TMP_BODY}" >&2 || true
    echo "----------------------------------" >&2
    fail "${name} (expected HTTP ${expect}, got ${code})"
  fi
  pass "${name} (HTTP ${expect})"
}

# Стек должен быть поднят и готов (apiserver при старте делает FLUSHDB на redis —
# поэтому токен сеется строго ПОСЛЕ готовности, см. check_upload ниже).
echo "--- waiting for stack readiness: GET ${BASE}/files/ (up to 60s)"
# Готовность: проба ${BASE}/files/ без токена (nginx location /files:
# rewrite /files/(.*) /$1 -> GET / шлюза; это пинг-роут шлюза, как GET /
# оригинального fileserver).
# Признаки готовности: тело "OK" (auth отключён: S3GW_AUTH_ENABLED=false —
# пинг отвечает без токена) или 401 (auth включён — шлюз требует токен). Оба
# кода означают, что nginx маршрутизирует /files/* на живой s3-gateway.
# 404 на /files/* НЕ готовность — симптом сломанной маршрутизации
# (например, stale-DNS nginx: "все /files/* -> 404"). HTML-заглушка nginx
# (200 + html) НЕ считается готовностью — поэтому проверяем именно тело,
# а не код; проба на /files/health-probe не годится: у шлюза нет такого
# роута (401 при auth — только из-за auth-посредника; без auth — 404).
for i in $(seq 1 60); do
  probe_code=$(curl -sS -o "${TMP_BODY}" -w '%{http_code}' "${BASE}/files/" 2>/dev/null || true)
  probe_body=$(cat "${TMP_BODY}" 2>/dev/null || true)
  if [[ "$probe_body" == "OK" || "$probe_code" == "401" ]]; then
    break
  fi
  sleep 1
  if [[ "$i" == "60" ]]; then
    ${STACK} logs s3-gateway rustfs webserver >&2 || true
    fail "stack not ready at ${BASE} within 60s"
  fi
done
pass "stack ready (nginx -> gateway responding)"

echo "--- checks"

# 1. nginx alias: fileserver внутри сети отвечает OK
out=$(${STACK} exec -T webserver python3 -c \
  "import urllib.request; print(urllib.request.urlopen('http://fileserver:8081/', timeout=5).read().decode())")
[[ "$out" == "OK" ]] || fail "check_alias: expected OK, got: ${out}"
pass "check_alias (webserver -> fileserver:8081 == OK)"

# 2. upload: токен в redis (после старта стека — FLUSHDB apiserver уже прошёл),
# затем multipart POST на ${BASE}/files/ (nginx rewrite ^/files$ / -> POST / шлюза).
# ВАЖНО: -F "path=@file" с filename, иначе часть уйдёт как строка и будет пропущена.
head -c 64 /dev/urandom | base64 > "${TMP_SRC}"
${STACK} exec -T redis redis-cli SET "${TOKEN_KEY}" '{"company": "default", "user": "smoke"}' >/dev/null
pass "token seeded into redis (${TOKEN_KEY})"
check "check_upload (POST ${BASE}/files/ with token)" 200 \
  "${AUTH[@]}" -F "smoke/test.txt=@${TMP_SRC}" "${BASE}/files/"
body=$(cat "${TMP_BODY}")
[[ "$body" == *'"smoke/test.txt"'* ]] \
  || fail "check_upload: response body does not contain smoke/test.txt (got: ${body})"
pass "check_upload body contains smoke/test.txt"

# 3. download: тело равно загруженному
check "check_download (GET ${BASE}/files/smoke/test.txt)" 200 \
  "${AUTH[@]}" "${BASE}/files/smoke/test.txt"
[[ "$(cat "${TMP_BODY}")" == "$(cat "${TMP_SRC}")" ]] \
  || fail "check_download: body != source file"
pass "check_download body == source file"

# 4. range: bytes=0-3 -> 206, Content-Range: bytes 0-3/<len>, тело = первые 4 байта
len=$(wc -c < "${TMP_SRC}" | tr -d ' ')
code=$(curl -sS -D "${TMP_RANGE_HDRS}" -o "${TMP_RANGE}" -w '%{http_code}' \
  "${AUTH[@]}" -H "Range: bytes=0-3" "${BASE}/files/smoke/test.txt" 2>/dev/null) || true
[[ "$code" == "206" ]] || fail "check_range: expected HTTP 206, got ${code}"
grep -qi "^Content-Range: bytes 0-3/${len}" "${TMP_RANGE_HDRS}" \
  || fail "check_range: missing 'Content-Range: bytes 0-3/${len}' (headers: $(cat "${TMP_RANGE_HDRS}"))"
cmp -s "${TMP_RANGE}" <(head -c 4 "${TMP_SRC}") \
  || fail "check_range: body != first 4 bytes"
pass "check_range (206, Content-Range bytes 0-3/${len}, body = first 4 bytes)"

# 5. без токена -> 401
code=$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/files/smoke/test.txt" 2>/dev/null) || true
[[ "$code" == "401" ]] || fail "check_no_token_401: expected 401, got ${code}"
pass "check_no_token_401 (GET without token -> 401)"

# 6. объект реально лежит в RustFS: boto3 из контейнера s3-gateway, path-style,
# env берутся ИЗ контейнера (S3GW_S3_*), creds не хардкодим.
${STACK} exec -T s3-gateway python3 - <<'PYEOF' || fail "check_object_in_rustfs: smoke/test.txt not found in bucket"
import os
import boto3
from botocore.config import Config

s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["S3GW_S3_ENDPOINT_URL"],
    aws_access_key_id=os.environ["S3GW_S3_ACCESS_KEY"],
    aws_secret_access_key=os.environ["S3GW_S3_SECRET_KEY"],
    config=Config(s3={"addressing_style": "path"}),
)
keys = [
    obj["Key"]
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=os.environ["S3GW_S3_BUCKET"])
    for obj in page.get("Contents", [])
]
assert "smoke/test.txt" in keys, f"smoke/test.txt missing, bucket keys: {keys}"
PYEOF
pass "check_object_in_rustfs (smoke/test.txt present in bucket)"

# 7. delete: DELETE -> 200, повторный GET -> 404
check "check_delete (DELETE ${BASE}/files/smoke/test.txt)" 200 \
  "${AUTH[@]}" -X DELETE "${BASE}/files/smoke/test.txt"
check "check_delete (GET after delete -> 404)" 404 \
  "${AUTH[@]}" "${BASE}/files/smoke/test.txt"

# 8. итог
echo
echo "ALL SMOKE CHECKS PASSED (${CHECKS} checks)"
