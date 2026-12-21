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
# SAN доменов обязателен: с strict-sni haproxy отклоняет handshake
# (alert unrecognized_name), если SNI не совпадает ни с одним сертификатом.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:secp384r1 -nodes \
  -keyout "$TMP/key.pem" -out "$TMP/cert.pem" \
  -days 1 -subj "/CN=bootstrap.invalid" \
  -addext "subjectAltName=DNS:clearml.lenowmain.ru,DNS:*.clearml.lenowmain.ru" \
  >/dev/null 2>&1
cat "$TMP/cert.pem" "$TMP/key.pem" > /certs/_bootstrap.pem
chmod 600 /certs/_bootstrap.pem
rm -rf "$TMP"
echo "created /certs/_bootstrap.pem"