.PHONY: install test serve serve-otel chaos breaker-compare agent litellm-demo verify tasks baseline-mock report up down embeddings slo slo-check dashboards dashboards-check

install:
	pip install -e ".[dev]"

test:
	python -m pytest -q

serve:
	GW_ENV_FILE=.env uvicorn gateway.main:app --reload --reload-include '*.yaml' --port 8000

# The same, sending traces and metrics to the compose stack's OTel Collector (make up), so Prometheus,
# the SLO alerts and the dashboards see this gateway.
serve-otel:
	OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 $(MAKE) serve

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

# Regenerate slo/rules/<spec>.rules.yml from each SLO spec in slo/specs (Sloth, in Docker).
SLOTH ?= ghcr.io/slok/sloth:v0.16.0
PROMETHEUS_IMAGE ?= prom/prometheus:v2.53.0
SLO_SPECS := $(notdir $(wildcard slo/specs/*.yml))
slo:
	$(foreach spec,$(SLO_SPECS),docker run --rm -v "$(CURDIR)/slo:/slo" $(SLOTH) generate -i /slo/specs/$(spec) -o /slo/rules/$(basename $(spec)).rules.yml &&) true

# Validate every rules file and run the alert unit tests in slo/tests.
slo-check:
	docker run --rm --entrypoint promtool -v "$(CURDIR)/slo:/slo" $(PROMETHEUS_IMAGE) check rules $(addprefix /,$(wildcard slo/rules/*.yml))
	docker run --rm --entrypoint promtool -v "$(CURDIR)/slo:/slo" -w /slo/tests $(PROMETHEUS_IMAGE) test rules slo.test.yml

# Regenerate the Grafana dashboards in slo/dashboards from build.py; the compose stack's Grafana loads them.
dashboards:
	python slo/dashboards/build.py

# Run every dashboard query against the local Prometheus.
dashboards-check:
	python slo/dashboards/build.py --check http://localhost:9090

# A chaos experiment against the local stack (make up first): EXP=provider-errors | provider-errors-try |
# failover | slow-first-token.
# Starts its own fake upstream and gateway on ports 8101 and 8100. Free: every model is fake.
# On macOS it runs under caffeinate, so the laptop doesn't sleep through the timeline.
EXP ?= provider-errors
chaos:
	$(shell command -v caffeinate >/dev/null && echo caffeinate -i) python -m chaos.run $(EXP)

# Both breaker.without_fallback settings side by side, about 2 minutes. Needs no stack.
breaker-compare:
	$(shell command -v caffeinate >/dev/null && echo caffeinate -i) python -m chaos.breaker

# The reference agent (agents/reference.py) with its own fake upstream and gateway (ports 8101 and 8100), its
# telemetry sent to the local stack: 4 workers, one task a second each, for DURATION seconds. Steady traffic,
# because Prometheus rate() needs two samples of a series and a short run exports only once.
# LOOP and TOOL_ERRORS are the shares of tasks and tool calls to break.
DURATION ?= 120
LOOP ?= 0
TOOL_ERRORS ?= 0
agent:
	python -m agents.reference --demo --duration-s $(DURATION) --rate 1 --loop-rate $(LOOP) --tool-error-rate $(TOOL_ERRORS)

# The vendor-neutral SLO pack against LiteLLM (make up first): LiteLLM in Docker on port 4000, the fake upstream
# on 8101, the reference agent through LiteLLM in three phases (about 3 minutes). Free: every model is fake.
litellm-demo:
	python -m chaos.litellm_demo
