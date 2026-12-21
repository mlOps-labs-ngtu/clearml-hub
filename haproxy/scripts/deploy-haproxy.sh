#!/bin/sh
#
# Hook lego: вызывается ПОСЛЕ успешного выпуска/обновления (через --deploy-hook).
# Копирует готовый .pem, сгенерированный lego, в каталог сертификатов HAProxy
# (общий том haproxy_certs) и отправляет reload в мастер-сокет.
#
set -eu

: "${LEGO_CERT_NAME:?LEGO_CERT_NAME не задан в окружении контейнера}"
: "${LEGO_PATH:=/data}"
: "${HAPROXY_CERTS_DIR:=/certs}"

MASTER_SOCKET="$HAPROXY_CERTS_DIR/haproxy-master.sock"

# Путь к нативному .pem файлу от lego
SRC="$LEGO_PATH/certificates/${LEGO_CERT_NAME}.pem"
DST="$HAPROXY_CERTS_DIR/${LEGO_CERT_NAME}.pem"
TMP="$DST.tmp"

echo "[deploy-haproxy] Копирую готовый $SRC в папку назначения..."

if [ ! -f "$SRC" ]; then
  echo "[deploy-haproxy] ERROR: Файл $SRC не найден! Проверь, добавлен ли флаг --pem в run-lego.sh" >&2
  exit 1
fi

# Пишем атомарно через .tmp + mv (haproxy работает от root — chown не нужен)
cp "$SRC" "$TMP"
chmod 600 "$TMP"
mv "$TMP" "$DST"

echo "[deploy-haproxy] $DST готов (size=$(wc -c <"$DST") bytes)"

# Обновляем файл-маркер для хелсчеков
date -Iseconds >"$LEGO_PATH/.last-success" || true

if [ -S "$MASTER_SOCKET" ]; then
  echo "[deploy-haproxy] Отправляю команду reload в мастер-сокет HAProxy..."

  # -t 10 заставит socat подождать до 10 секунд ответа (дефолтный таймаут 0.5с мал)
  RELOAD_OUT=$(echo "reload" | socat -t 10 stdio UNIX-CONNECT:"$MASTER_SOCKET" 2>&1 || true)

  # HAProxy возвращает статус успешного парсинга конфига и релоада
  if echo "$RELOAD_OUT" | grep -q "Success=1"; then
    echo "[deploy-haproxy] HAProxy reload (Success=1) -> OK!"
  else
    echo "[deploy-haproxy] WARN: HAProxy reload завершился с ошибкой или таймаутом!"
    echo "[deploy-haproxy] Лог сокета:"
    echo "$RELOAD_OUT"
  fi
else
  echo "[deploy-haproxy] WARN: Мастер-сокет $MASTER_SOCKET не найден, reload пропущен"
fi
