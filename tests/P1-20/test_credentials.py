import secrets

import pytest

from app.credentials import CredentialUnavailable, seal, unseal


def test_secret_stays_bound_to_one_resource_version(monkeypatch):
    binding = "model:1:4:3:v2"
    secret = "内网服务-" + secrets.token_hex(20)
    monkeypatch.delenv("AET_MASTER_KEY", raising=False)
    with pytest.raises(CredentialUnavailable):
        seal(secret, binding)
    monkeypatch.setenv("AET_MASTER_KEY", secrets.token_hex(32))
    blob = seal(secret, binding)
    assert secret.encode() not in blob
    assert unseal(blob, binding) == secret
    assert blob != seal(secret, binding)
    for wrong in ("model:1:4:3:v1", "model:1:4:2:v2", "variable:1:4:3:v2"):
        with pytest.raises(CredentialUnavailable):
            unseal(blob, wrong)
    monkeypatch.setenv("AET_MASTER_KEY", secrets.token_hex(32))
    with pytest.raises(CredentialUnavailable):
        unseal(blob, binding)
