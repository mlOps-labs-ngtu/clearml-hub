# Makefile — локальный запуск и обслуживание стека ClearML (фаза 2: rustfs + s3-gateway)
#
# Цели:
#   make env                 создать .env из example.env, секретные значения — случайные
#                            (RUSTFS_ACCESS_KEY/SECRET_KEY, MONGO_EXP_PASS;
#                            CLEARML_BASE_URL — переменной BASE_URL, по умолчанию localhost:8443).
#                            Если .env уже существует — отказ; пересоздание: make env FORCE=1
#   make up                  убедиться, что .env есть, + docker compose up -d --build
#   make down                остановить стек (данные сохраняются; -v отсутствует НАМЕРЕННО)
#   make ps                  статус стека
#   make logs S=apiserver    follow-логи сервиса S (без S — все)
#   make smoke               smoke-тест nginx -> s3-gateway -> rustfs
#   make webserver-restart   перечитать nginx (stale-DNS кэш после recreate контейнеров)
#   make service-creds       извлечь сервисные креды fileserver из дефолтного
#                            secure.conf образа apiserver и записать в .env —
#                            нужны для валидации «холодных» токенов шлюзом
#
# Примеры:
#   make env                                              # локально, BASE_URL=http://localhost:8443
#   make env BASE_URL=https://clearml.lenowmain.ru FORCE=1
#   make up && make service-creds && make up s3-gateway && make webserver-restart

COMPOSE ?= docker compose
ENV_FILE ?= .env
BASE_URL ?= http://localhost:8443
S ?=

.PHONY: env up down ps logs smoke webserver-restart service-creds

env:
	@if [ -f "$(ENV_FILE)" ] && [ "$(FORCE)" != "1" ]; then \
		echo "$(ENV_FILE) уже существует — пересоздание: make env FORCE=1"; \
		exit 1; \
	fi
	@cp example.env "$(ENV_FILE)"
	@AK=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 20); \
	SK=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 40); \
	MP=$$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 24); \
	sed -i \
		-e "s|^RUSTFS_ACCESS_KEY=.*|RUSTFS_ACCESS_KEY=$$AK|" \
		-e "s|^RUSTFS_SECRET_KEY=.*|RUSTFS_SECRET_KEY=$$SK|" \
		-e "s|^MONGO_EXP_USER=.*|MONGO_EXP_USER=admin|" \
		-e "s|^MONGO_EXP_PASS=.*|MONGO_EXP_PASS=$$MP|" \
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

webserver-restart:
	$(COMPOSE) restart webserver

service-creds:
	@out=$$($(COMPOSE) exec -T apiserver sh -c "sed -n '/fileserver {/,/}/p' /opt/clearml/apiserver/config/default/secure.conf 2>/dev/null"); \
	k=$$(echo "$$out" | grep user_key | sed 's/.*"\(.*\)".*/\1/'); \
	s=$$(echo "$$out" | grep user_secret | sed 's/.*"\(.*\)".*/\1/'); \
	if [ -z "$$k" ] || [ -z "$$s" ]; then \
		echo "не удалось извлечь креды — стек поднят? (make up)"; \
		echo "Ожидаемый источник: /opt/clearml/apiserver/config/default/secure.conf (см. docs/migration-runbook.md, раздел 2)"; \
		exit 1; \
	fi; \
	sed -i \
		-e "s|^CLEARML_FILESERVER_SERVICE_KEY=.*|CLEARML_FILESERVER_SERVICE_KEY=$$k|" \
		-e "s|^CLEARML_FILESERVER_SERVICE_SECRET=.*|CLEARML_FILESERVER_SERVICE_SECRET=$$s|" \
		"$(ENV_FILE)"; \
	echo "OK: сервисные креды fileserver записаны в $(ENV_FILE)"; \
	echo "Применить: $(COMPOSE) up -d s3-gateway && make webserver-restart"