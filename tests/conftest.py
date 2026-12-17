import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from gateway.api.app import create_app
from gateway.config import load_config
from gateway.telemetry import Telemetry


@pytest.fixture
def cfg():
    cfg = load_config("config/gateway.mock.yaml")
    cfg.reliability.retry.base_delay_s = 0  # no real waiting in tests
    return cfg


@pytest.fixture
def span_exporter():
    return InMemorySpanExporter()


@pytest.fixture
def metric_reader():
    return InMemoryMetricReader()


@pytest.fixture
def telemetry(span_exporter, metric_reader):
    return Telemetry(span_processors=[SimpleSpanProcessor(span_exporter)],
                     metric_readers=[metric_reader], from_env=False)


@pytest.fixture
def client(cfg, telemetry):
    return TestClient(create_app(cfg, telemetry))
