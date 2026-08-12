#!/bin/sh
# Запускается штатным entrypoint-механизмом образа nginx (docker-entrypoint.d/)
# ДО старта nginx. listen 443 ssl в конфиге ссылается на файлы сертификата —
# на самом первом старте, до первого `certbot certonly`, их ещё нет, и nginx
# отказался бы стартовать вовсе. Кладём самоподписанную заглушку по тому же
# пути, что и настоящий сертификат: certbot её просто перезапишет, конфиг
# менять между «до» и «после» не нужно.
set -eu

: "${MINIAPP_HOST:?MINIAPP_HOST не задан}"
CERT_DIR="/etc/letsencrypt/live/${MINIAPP_HOST}"

if [ ! -s "${CERT_DIR}/fullchain.pem" ]; then
    echo "Сертификата ещё нет, генерирую самоподписанную заглушку для ${MINIAPP_HOST}"
    mkdir -p "${CERT_DIR}"
    openssl req -x509 -nodes -newkey rsa:2048 -days 3650 \
        -subj "/CN=${MINIAPP_HOST}" \
        -keyout "${CERT_DIR}/privkey.pem" \
        -out "${CERT_DIR}/fullchain.pem"
fi
