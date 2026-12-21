# Makefile — локальный запуск и обслуживание стека ClearML (фаза 2: rustfs + s3-gateway)
#
# Цели:
#   make env                 создать .env из example.env, секретные значения — случайные
#                            (RUSTFS_ACCESS_KEY/SECRET_KEY, MONGO_EXP_PASS, HAPROXY_STATS_PASS;
#                            CLEARML_BASE_URL — переменной BASE_URL, по умолчанию
#                            https://clearml.lenowmain.ru (HAProxy, см. runbook §10)).
#                            Если .env уже существует — отказ; пересоздание: make env FORCE=1
#   make up                  убедиться, что .env есть, + docker compose up -d --build
#   make down                остановить стек (данные сохраняются; -v отсутствует НАМЕРЕННО)
#   make ps                  статус стека
#   make logs S=apiserver    follow-логи сервиса S (без S — все)
#   make smoke               smoke-тест nginx -> s3-gateway -> rustfs
#   make smoke-cold          cold-token проверка: валидация незакешированного
#                            токена через apiserver (временный юзер, авт. уборка)
#   make webserver-restart   перечитать nginx (stale-DNS кэш после recreate контейнеров)
#   make service-creds       сгенерировать СВОИ сервисные креды __fileserver__:
#                            случайная пара key/secret -> clearml/config/secure.conf
#                            (bind-mounted в apiserver, переопределяет статические
#                            константы образа) + .env. Пересоздание: FORCE=1
#   make haproxy-cfg         отрендерить haproxy/haproxy.cfg из .env (Jinja-шаблон,
#                            хэш HAPROXY_STATS_PASS через openssl passwd -6)
#   make cert                ручной запуск выпуска/продления сертификата (lego, DNS-01 Regru)
#
# Примеры:
#   make env                                              # локально, BASE_URL=https://clearml.lenowmain.ru
#   make env BASE_URL=https://clearml.lenowmain.ru FORCE=1
#   make up && make service-creds && make up apiserver s3-gateway && make webserver-restart

COMPOSE ?= docker compose
ENV_FILE ?= .env
SECURE_CONF ?= clearml/config/secure.conf
BASE_URL ?= https://clearml.lenowmain.ru
S ?=

.PHONY: env up down ps logs smoke smoke-cold webserver-restart service-creds bootstrap-certs haproxy-cfg cert

env:
	@if [ -f "$(ENV_FILE)" ] && [ "$(FORCE)" != "1" ]; then \
		echo "$(ENV_FILE) уже существует — пересоздание: make env FORCE=1"; \
		exit 1; \
	fi
	@cp example.env "$(ENV_FILE)"
	@AK=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 20); \
	SK=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 40); \
	MP=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 24); \
	HP=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 24); \
	sed -i \
		-e "s|^RUSTFS_ACCESS_KEY=.*|RUSTFS_ACCESS_KEY=$$AK|" \
		-e "s|^RUSTFS_SECRET_KEY=.*|RUSTFS_SECRET_KEY=$$SK|" \
		-e "s|^MONGO_EXP_USER=.*|MONGO_EXP_USER=admin|" \
		-e "s|^MONGO_EXP_PASS=.*|MONGO_EXP_PASS=$$MP|" \
		-e "s|^HAPROXY_STATS_PASS=.*|HAPROXY_STATS_PASS=$$HP|" \
		-e "s|^CLEARML_BASE_URL=.*|CLEARML_BASE_URL=$(BASE_URL)|" \
		"$(ENV_FILE)"; \
	chmod 600 "$(ENV_FILE)"; \
	echo "OK: $(ENV_FILE) — случайные секреты сгенерированы, chmod 600"; \
	echo "Примечание: CLEARML_FILESERVER_SERVICE_KEY/SECRET оставлены пустыми — заполнить: make service-creds"

up:
	@if [ ! -f "$(ENV_FILE)" ]; then $(MAKE) env; fi
	$(COMPOSE) up -d --build
	@echo "OK: стек поднят. Если /files начнёт отдавать 404 после recreate контейнеров — make webserver-restart"

down:
	$(COMPOSE) down

ps:
	$(COMPOSE) ps

logs:
	$(COMPOSE) logs -f --tail=100 $(S)

smoke:
	STACK="$(COMPOSE)" bash scripts/smoke-test.sh

smoke-cold:
	STACK="$(COMPOSE)" bash scripts/smoke-cold-test.sh

bootstrap-certs:
	$(COMPOSE) --profile bootstrap run --rm bootstrap

haproxy-cfg:
	@test -f $(ENV_FILE) || { echo "$(ENV_FILE) нет — make env"; exit 1; }
	conda run -n clearml-tools python scripts/render_haproxy_cfg.py
	@echo "OK: haproxy/haproxy.cfg сгенерирован. Применить: $(COMPOSE) restart haproxy"

cert:
	$(COMPOSE) run --rm lego

webserver-restart:
	$(COMPOSE) restart webserver

service-creds:
	@if [ ! -f "$(ENV_FILE)" ]; then echo "$(ENV_FILE) не найден — сначала: make env"; exit 1; fi
	@if [ -f "$(SECURE_CONF)" ] && [ "$(FORCE)" != "1" ]; then \
		echo "$(SECURE_CONF) уже существует — пересоздание: make service-creds FORCE=1"; \
		exit 1; \
	fi
	@mkdir -p $(dir $(SECURE_CONF))
	@K=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 32); \
	S=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 64); \
	printf 'credentials {\n    fileserver {\n        user_key: "%s"\n        user_secret: "%s"\n    }\n}\n' "$$K" "$$S" > "$(SECURE_CONF)"; \
	chmod 600 "$(SECURE_CONF)"; \
	sed -i \
		-e "s|^CLEARML_FILESERVER_SERVICE_KEY=.*|CLEARML_FILESERVER_SERVICE_KEY=$$K|" \
		-e "s|^CLEARML_FILESERVER_SERVICE_SECRET=.*|CLEARML_FILESERVER_SERVICE_SECRET=$$S|" \
		"$(ENV_FILE)"; \
	echo "OK: сгенерированы свои сервисные креды __fileserver__:"; \
	echo "  $(SECURE_CONF) (chmod 600) и .env"; \
	echo "Применить: $(COMPOSE) up -d apiserver s3-gateway && make webserver-restart"