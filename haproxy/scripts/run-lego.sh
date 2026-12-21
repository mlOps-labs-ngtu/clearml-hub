#!/bin/sh
#
# Обёртка над `lego` для контейнера (совместимо с Lego v5+):
#   - lego run автоматически выполняет и выпуск, и обновление сертификата;
#   - после успешного выпуска/обновления вызывается единый --deploy-hook
#     (deploy-haproxy.sh: копирование pem в том haproxy + reload по master-socket).
#
# Обязательные env (см. example.env): LEGO_EMAIL, LEGO_DOMAINS, LEGO_CERT_NAME,
# REGRU_USERNAME, REGRU_PASSWORD (DNS-01 провайдер Regru).
#
set -eu

: "${LEGO_EMAIL:?LEGO_EMAIL не задан}"
: "${LEGO_DOMAINS:?LEGO_DOMAINS не задан}"
: "${LEGO_CERT_NAME:?LEGO_CERT_NAME не задан}"
: "${REGRU_USERNAME:?REGRU_USERNAME не задан}"
: "${REGRU_PASSWORD:?REGRU_PASSWORD не задан}"
: "${LEGO_PATH:=/data}"
: "${RENEW_DAYS:=30}"
: "${LEGO_SERVER:=https://acme-v02.api.letsencrypt.org/directory}"

CERT_FILE="$LEGO_PATH/certificates/${LEGO_CERT_NAME}.pem"

# socat нужен deploy-hook'у для общения с UNIX-сокетом HAProxy
if ! command -v socat >/dev/null 2>&1; then
  echo "[lego-runner] Устанавливаю socat..."
  apk add --no-cache socat >/dev/null
fi

echo "[lego-runner] domain args: $LEGO_DOMAINS"
echo "[lego-runner] cert file:   $CERT_FILE"
echo "[lego-runner] server:      $LEGO_SERVER"
echo "[lego-runner] $(date -Iseconds) запуск проверки/выпуска сертификатов (lego run)"

/lego run \
  --accept-tos \
  --pem \
  --email "$LEGO_EMAIL" \
  --domains "$LEGO_DOMAINS" \
  --path "$LEGO_PATH" \
  --dns regru \
  --key-type ec384 \
  --server "$LEGO_SERVER" \
  --renew-days "$RENEW_DAYS" \
  --dns.resolvers "8.8.8.8:53,1.1.1.1:53" \
  --deploy-hook "/scripts/deploy-haproxy.sh" ||
  echo "[lego-runner] lego run завершился с ошибкой (продолжаем)"
