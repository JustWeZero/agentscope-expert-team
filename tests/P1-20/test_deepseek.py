"""No public requests or actual credentials in these checks."""

import asyncio

import pytest
from pydantic import ValidationError

from app.models.network import Target
from app.models.releases import Draft
from contracts.models import Blocked
from deploy.dev import model


def test_official_only(tmp_path, monkeypatch):
    monkeypatch.setattr(model, "ROOT", tmp_path)
    monkeypatch.delenv(model.SETTING, raising=False)
    key = tmp_path / "test key.txt"
    key.write_text("test-only-long-secret\n", encoding="utf-8-sig")
    (tmp_path / ".env").write_text(f'{model.SETTING}="{key}"\n', encoding="utf8")
    service = model.live_model()
    assert service.model == "deepseek-flash"
    assert service.secret == "test-only-long-secret"
    assert service.secret not in repr(service) + str(service.target)
    target = Target(**service.target)
    for suffix in ("/models", "/chat/completions"):
        url = "https://api.deepseek.com" + suffix
        assert asyncio.run(target.resolve(url, {})) == (url, {})
    with pytest.raises(Blocked):
        asyncio.run(target.resolve(target.base + "/responses", {}))
    for changed in (
        {"base": "https://models.example"},
        {"ca_file": "custom.pem"},
        {"networks": ["10.1.0.0/16"]},
    ):
        with pytest.raises(ValidationError):
            Target(**(service.target | changed))
    with pytest.raises(ValidationError):
        Draft(
            provider=service.provider,
            model=service.model,
            credential=service.secret,
            protocol="responses",
            context_limit=2048,
        )
    key.unlink()
    with pytest.raises(SystemExit):
        model.live_model()


def test_unconfigured_local_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(model, "ROOT", tmp_path)
    monkeypatch.delenv(model.SETTING, raising=False)
    key = tmp_path / "fixture"
    key.write_text("dummy-local-key")
    monkeypatch.setenv("AET_TEST_VLLM_KEY_FILE", str(key))
    monkeypatch.setenv("AET_TEST_VLLM_PORT", "19090")
    assert model.live_model().base == "http://127.0.0.1:19090/v1"
