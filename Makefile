export SOURCE_DB_URL ?= postgresql+psycopg2://legacy:legacy@localhost:5434/legacy_crm
export TARGET_DB_URL ?= postgresql+psycopg2://modern:modern@localhost:5435/core_banking
export MASKING_SECRET ?= local-dev-secret-change-me

CUSTOMERS ?= 5000

.PHONY: up down seed inspect plan migrate reconcile test clean

up:
	docker compose up -d --wait

down:
	docker compose down -v

seed:
	python scripts/seed_source.py --customers $(CUSTOMERS)

inspect:
	dbmig inspect

plan:
	dbmig plan

migrate:
	dbmig run --recreate

reconcile:
	dbmig reconcile

test:
	TEST_PG_URL=postgresql+psycopg2://legacy:legacy@localhost:5434/postgres pytest -v

clean:
	rm -rf reports .pytest_cache
