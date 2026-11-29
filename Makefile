.PHONY: up down migrate seed run test reset demo lint

up:        ## start Postgres and wait until healthy
	docker compose up -d --wait db

down:
	docker compose down

migrate:
	uv run alembic upgrade head

seed:
	uv run python -m app.seed

run:
	uv run uvicorn app.main:app --reload --port 8000

test:
	uv run pytest -q

lint:
	uv run ruff check .

reset:     ## destroy the DB volume and rebuild from scratch
	docker compose down -v
	$(MAKE) up migrate seed

demo:
	./examples/demo.sh
