.PHONY: up down build test example login migrate gpu-up gpu-build gpu-down gpu-logs

COMPOSE_GPU = docker compose -f docker-compose.yml -f docker-compose.gpu.yml

up:            ## поднять весь stack (dev)
	docker compose up -d --build

down:          ## остановить
	docker compose down

build:
	docker compose build

test:          ## pytest в локальном venv + node --test для web-bot
	./venv/bin/python -m pytest
	node --test web-bot/test/

example:       ## пересобрать .env.example из реестра
	./venv/bin/python -m mnema.core.registry > .env.example

login:         ## headful перелогин Zoom-сессии (порты 8080-8100 должны быть свободны)
	@# Предохранители из AGENTS.md (аудит 12.2026): не пересоздавать web-bot
	@# поверх живой записи и не падать молча на занятых портах.
	@./scripts/check-active-jobs.sh || { \
		echo "ERROR: есть активные записи — сначала docker compose stop web-bot"; exit 1; }
	@bash -c 'p=8080; while [ $$p -le 8100 ]; do \
		if ss -ltn 2>/dev/null | grep -q ":$$p "; then \
			echo "ERROR: порт $$p занят — make login требует свободные 8080-8100"; exit 1; fi; \
		p=$$((p+1)); done'
	HEADFUL=1 docker compose run --rm --service-ports web-bot

migrate:       ## применить alembic-миграции (в контейнере api; на сервере — с тремя -f)
	docker compose build api
	docker compose run --rm --no-deps api python -m alembic upgrade head

# --- GPU-версия (worker с CUDA; нужен nvidia-container-toolkit) ----------------
gpu-build:     ## собрать GPU-образ worker'а
	$(COMPOSE_GPU) build worker

gpu-up:        ## поднять stack, worker на GPU
	$(COMPOSE_GPU) up -d --build

gpu-down:      ## остановить GPU-stack
	$(COMPOSE_GPU) down

gpu-logs:      ## логи GPU-worker'а
	$(COMPOSE_GPU) logs -f worker
