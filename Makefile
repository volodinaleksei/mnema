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

example:       ## пересобрать .env.example из реестра (FT-37)
	./venv/bin/python -m mnema.core.registry > .env.example

login:         ## headful перелогин Zoom-сессии (порты 8080-8100 должны быть свободны)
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
