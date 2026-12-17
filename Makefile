.PHONY: install test serve verify tasks baseline-mock report up down embeddings

install:
	pip install -e ".[dev]"

test:
	python -m pytest -q

serve:
	GW_ENV_FILE=.env uvicorn gateway.main:app --reload --reload-include '*.yaml' --port 8000

tasks:
	python -m evals.tasks.generate_family_a

# Pipeline check only: mock providers + mock oracle. These numbers are NOT results.
baseline-mock:
	python -m evals.runner run --inprocess --mock-oracle --route frontier_only --label mock-frontier-only --split holdout --k 5 --out evals/results/mock
	python -m evals.runner run --inprocess --mock-oracle --route small_only --label mock-small-only --split holdout --k 5 --out evals/results/mock
	python -m evals.runner report --results evals/results/mock

report:
	python -m evals.runner report --results evals/results --csv evals/results/points.csv

up:
	docker compose -f deploy/docker-compose.yml up --build

down:
	docker compose -f deploy/docker-compose.yml down

# One live request per tier through the real adapters (needs config/gateway.yaml + .env)
verify:
	python -m gateway.verify --config config/gateway.yaml --env-file .env

# Start the embedding service and create <model>-t4: the same model capped at 4 threads. Uncapped, it starts
# one thread per core and a lookup took 630 ms instead of 5 ms on a 15-core Mac.
EMBED_MODEL ?= all-minilm
embeddings:
	docker compose -f deploy/docker-compose.yml up -d --wait embeddings
	docker compose -f deploy/docker-compose.yml exec -T embeddings ollama pull $(EMBED_MODEL)
	docker compose -f deploy/docker-compose.yml exec -T embeddings sh -c 'printf "FROM $(EMBED_MODEL)\nPARAMETER num_thread 4\n" > /tmp/Modelfile && ollama create $(EMBED_MODEL)-t4 -f /tmp/Modelfile'
