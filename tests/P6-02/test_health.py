"""Fast guards for production configuration and public probe boundaries."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api import app
from app.identity import Rejected
from deploy.compose.service import configure


@pytest.fixture
def valid(monkeypatch):
    pool = uuid4()
    for key, value in {
        "AET_ARCH": "amd64",
        "AET_POOL": str(pool),
        "AET_TRACE": "0",
        "TASK_ADMISSION_OPEN": "1",
        "AET_SLOW_MS": "15000",
        "AET_MODEL_TARGETS": "[]",
    }.items():
        monkeypatch.setenv(key, value)
    return pool


def test_valid_deployment(valid, monkeypatch):
    monkeypatch.setenv(
        "AET_MODEL_TARGETS",
        json.dumps(
            [
                {
                    "id": "model",
                    "label": "内网",
                    "base": "https://model/v1",
                    "networks": ["10.0.0.0/8"],
                }
            ]
        ),
    )
    assert configure() == valid


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("AET_ARCH", "unknown"),
        ("AET_POOL", "abc"),
        ("AET_TRACE", "yes"),
        ("AET_SLOW_MS", "0"),
        ("TASK_ADMISSION_OPEN", "yes"),
        ("AET_MODEL_TARGETS", "{"),
        (
            "AET_MODEL_TARGETS",
            '[{"id":"deepseek","label":"test","base":"https://api.deepseek.com"}]',
        ),
        (
            "AET_MODEL_TARGETS",
            '[{"id":"model","label":"test","base":"https://model/v1","networks":["0.0.0.0/0"]}]',
        ),
        (
            "AET_MODEL_TARGETS",
            '[{"id":"model","label":"test","base":"https://model/v1","networks":["10.0.0.0/8"],"ca_file":"/etc/passwd"}]',
        ),
    ],
)
def test_invalid_deployment(valid, monkeypatch, field, value):
    monkeypatch.setenv(field, value)
    with pytest.raises((Rejected, ValueError)):
        configure()


def test_probes_without_database(monkeypatch):
    monkeypatch.delenv("MONITOR_DATABASE_URL", raising=False)
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"alive": True}
        response = client.get("/readyz")
        assert response.status_code == 503
        assert response.json() == {"ready": False}
        assert response.headers["cache-control"] == "no-store"
