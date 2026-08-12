FROM nginx:1.27-alpine

# openssl — самоподписанный сертификат-заглушка на самый первый старт (до
# того, как certbot успеет выпустить настоящий, см. entrypoint.sh).
# gettext — envsubst, подставляет MINIAPP_HOST в конфиг из переменной
# окружения (nginx.conf не может читать env напрямую).
RUN apk add --no-cache openssl gettext

COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY entrypoint.sh /docker-entrypoint.d/50-seed-self-signed-cert.sh
RUN chmod +x /docker-entrypoint.d/50-seed-self-signed-cert.sh
