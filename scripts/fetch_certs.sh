#!/usr/bin/env bash
# Скачивает сертификаты «Russian Trusted Root CA» в ./certs.
# Они нужны, чтобы обращаться к GigaChat с проверкой TLS
# (то есть с GIGACHAT_VERIFY_SSL=true). Dockerfile забирает их из ./certs
# и кладёт в системное хранилище образа.
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p certs

base="https://gu-st.ru/content/Other/doc"
for name in russian_trusted_root_ca_pem russian_trusted_sub_ca_pem; do
    echo "Скачиваю ${name}..."
    # Расширение обязательно .crt — update-ca-certificates игнорирует остальные.
    curl -fsSL "${base}/${name}.crt" -o "certs/${name}.crt"
done

echo
echo "Готово. Сертификаты в ./certs:"
ls -1 certs/*.crt
echo
echo "Теперь можно пересобрать образ и поставить GIGACHAT_VERIFY_SSL=true в .env:"
echo "  docker compose build"
