#!/usr/bin/env bash
# Интеграционная проверка clearml-s3-gateway на реальном RustFS.
# Запуск: cd s3-gateway && bash scripts/integration-test.sh
# При любом провале — nonzero exit; в конце: ALL CHECKS PASSED.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

COMPOSE="docker compose -f compose.integration.yaml"
BASE="http://127.0.0.1:18081"
TOKEN="integration-token"
AUTH=(-H "Authorization: Bearer ${TOKEN}")
CHECKS=0

cleanup() {
  echo "--- cleanup: ${COMPOSE} down -v"
  ${COMPOSE} down -v >/dev/null 2>&1 || true
  rm -f /tmp/s3gw_it_a.txt /tmp/s3gw_it_b.txt /tmp/s3gw_it_ok.txt \
    /tmp/s3gw_it_evil.txt /tmp/s3gw_it_sub.txt /tmp/s3gw_it_body /tmp/s3gw_it_hdrs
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
# Тело и заголовки ответа пишутся в файлы /tmp/s3gw_it_body /tmp/s3gw_it_hdrs.
check() {
  local name=$1 expect=$2
  shift 2
  local code
  code=$(curl -sS -o /tmp/s3gw_it_body -D /tmp/s3gw_it_hdrs -w '%{http_code}' "$@" 2>/dev/null) || true
  if [[ "$code" != "$expect" ]]; then
    echo "----- response for [$name] -----" >&2
    cat /tmp/s3gw_it_hdrs >&2 || true
    cat /tmp/s3gw_it_body >&2 || true
    echo "--------------------------------" >&2
    fail "${name} (expected HTTP ${expect}, got ${code})"
  fi
  pass "${name} (HTTP ${expect})"
}

body() { cat /tmp/s3gw_it_body; }
hdrs() { cat /tmp/s3gw_it_hdrs; }

echo "--- up: ${COMPOSE} up -d --build"
${COMPOSE} up -d --build

echo "--- waiting for gateway readiness at ${BASE}/ (up to 60s)"
for i in $(seq 1 60); do
  if [[ "$(curl -sS "${BASE}/" 2>/dev/null || true)" == "OK" ]]; then
    break
  fi
  sleep 1
  if [[ "$i" == "60" ]]; then
    ${COMPOSE} logs s3-gateway >&2 || true
    fail "gateway not ready at ${BASE}/ within 60s"
  fi
done
pass "gateway ready (GET / == OK)"

echo "--- seed auth token into redis (redis-branch of auth)"
${COMPOSE} exec -T redis redis-cli SET "token_${TOKEN}" '{"company": "default", "user": "u"}' >/dev/null
pass "token seeded into redis"

echo "--- checks"

# 1. ping без токена (не требует токена)
check "GET / without token -> 200 OK" 200 "${BASE}/"
[[ "$(body)" == "OK" ]] || fail "GET / body != OK (got: $(body))"

# 2. auth включён: download без токена -> 401
check "GET /missing without token -> 401" 401 "${BASE}/missing"

# 3. загрузка двух файлов с токеном
# ВАЖНО: файл грузится через -F "name=@file" — curl проставит filename в
# multipart-части. -F "name=value" без filename Starlette отдаёт как str
# (не UploadFile), и такие поля корректно пропускаются маршрутом (routes.upload).
printf 'hello' > /tmp/s3gw_it_a.txt
printf 'world' > /tmp/s3gw_it_b.txt
check "POST / two files with token -> 200" 200 \
  "${AUTH[@]}" "${BASE}/" \
  -F "a/1.txt=@/tmp/s3gw_it_a.txt" -F "b/2.txt=@/tmp/s3gw_it_b.txt"
b=$(body)
[[ "$b" == *'"a/1.txt"'* && "$b" == *'"b/2.txt"'* ]] \
  || fail "POST / body is not JSON array of keys (got: $b)"
[[ "$(head -c1 <<<"$b")" == "[" ]] || fail "POST / body is not a JSON array (got: $b)"

# 4. загрузка без токена -> 401
check "POST / without token -> 401" 401 -F "x.txt=y" "${BASE}/"

# 5. Content-Encoding: gzip -> 415
check "POST / with Content-Encoding: gzip -> 415" 415 \
  "${AUTH[@]}" -H "Content-Encoding: gzip" -F "g.txt=y" "${BASE}/"

# 6. traversal-поле -> 404, ok.txt НЕ сохранён (двухпроходная валидация)
printf 'keep' > /tmp/s3gw_it_ok.txt
printf 'pwn' > /tmp/s3gw_it_evil.txt
check "POST / with ../evil.txt field -> 404" 404 \
  "${AUTH[@]}" -F "ok.txt=@/tmp/s3gw_it_ok.txt" -F "../evil.txt=@/tmp/s3gw_it_evil.txt" \
  "${BASE}/"
check "GET /ok.txt after traversal upload -> 404" 404 "${AUTH[@]}" "${BASE}/ok.txt"

# 7. скачивание с токеном + Cache-Control
check "GET /a/1.txt with token -> hello" 200 "${AUTH[@]}" "${BASE}/a/1.txt"
[[ "$(body)" == "hello" ]] || fail "GET /a/1.txt body != hello (got: $(body))"
grep -qi "Cache-Control: public, max-age=300" <(hdrs) \
  || fail "GET /a/1.txt missing 'Cache-Control: public, max-age=300' (headers: $(hdrs))"
pass "GET /a/1.txt Cache-Control: public, max-age=300"

# 8. Range: bytes=0-3 -> 206 hell
check "GET /a/1.txt Range bytes=0-3 -> 206" 206 \
  "${AUTH[@]}" -H "Range: bytes=0-3" "${BASE}/a/1.txt"
[[ "$(body)" == "hell" ]] || fail "Range body != hell (got: $(body))"
grep -qi "Content-Range: bytes 0-3/5" <(hdrs) \
  || fail "Range response missing 'Content-Range: bytes 0-3/5' (headers: $(hdrs))"
pass "Range Content-Range: bytes 0-3/5"

# 9. ?download -> Content-Disposition: attachment
check "GET /a/1.txt?download -> 200" 200 "${AUTH[@]}" "${BASE}/a/1.txt?download"
grep -qi "Content-Disposition: attachment" <(hdrs) \
  || fail "GET /a/1.txt?download missing Content-Disposition: attachment (headers: $(hdrs))"
pass "GET /a/1.txt?download Content-Disposition: attachment"

# 10. DELETE + повторный GET -> 404
check "DELETE /a/1.txt with token -> 200" 200 "${AUTH[@]}" -X DELETE "${BASE}/a/1.txt"
check "GET /a/1.txt after delete -> 404" 404 "${AUTH[@]}" "${BASE}/a/1.txt"

# 11. delete_many: существующий + отсутствующий
check "POST /delete_many b/2.txt+missing -> 200" 200 \
  "${AUTH[@]}" -H "Content-Type: application/json" \
  -d '{"files": ["b/2.txt", "missing"]}' "${BASE}/delete_many"
b=$(body)
[[ "$b" == *'"b/2.txt"'* ]] || fail "delete_many: deleted does not contain b/2.txt (got: $b)"
[[ "$b" == *'"missing"'* ]] || fail "delete_many: errors does not contain missing (got: $b)"
pass "delete_many deleted={b/2.txt}, errors={missing}"

# 12. префикс-удаление: p/sub/1.txt по DELETE /delete_many {"files": ["p"]}
printf 'sub' > /tmp/s3gw_it_sub.txt
check "POST / upload p/sub/1.txt -> 200" 200 \
  "${AUTH[@]}" -F "p/sub/1.txt=@/tmp/s3gw_it_sub.txt" "${BASE}/"
check "POST /delete_many prefix p -> 200" 200 \
  "${AUTH[@]}" -H "Content-Type: application/json" \
  -d '{"files": ["p"]}' "${BASE}/delete_many"
b=$(body)
[[ "$b" == *'"p"'* ]] || fail "delete_many prefix: deleted does not contain p (got: $b)"
pass "delete_many prefix p -> deleted contains p"
check "GET /p/sub/1.txt after prefix delete -> 404" 404 "${AUTH[@]}" "${BASE}/p/sub/1.txt"

echo
echo "ALL CHECKS PASSED (${CHECKS} checks)"