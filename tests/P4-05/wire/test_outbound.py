import asyncio

import pytest

from app.connectors import security
from app.connectors.a2a import outbound
from peer import peer

run = asyncio.run


@pytest.fixture
def agent(monkeypatch):
    with peer() as service:
        monkeypatch.setenv("AET_MCP_ENDPOINTS", f"{service.card_url},{service.endpoint}")
        yield service


def test_preview_pins_one_interface_without_sending_credentials(agent):
    report = run(outbound.discover(agent.card_url, binding="JSONRPC"))
    assert report["auth"] == "bearer"
    assert report["binding"] == "JSONRPC"
    assert report["protocol_version"] == "1.0"
    assert report["endpoint_fingerprint"] == security.target(agent.endpoint).fingerprint
    assert report["skills"]["stock"]["input_modes"] == ["text/plain", "image/png"]
    assert agent.calls == [("GET", "/card", None, False)]
    agent.card["skills"][0]["description"] += " v2"
    assert report["fingerprint"] != run(outbound.discover(agent.card_url, binding="JSONRPC"))["fingerprint"]


def test_no_redirect_or_credential_after_url_change(agent):
    with pytest.raises(outbound.WireError, match="a2a_destination"):
        run(outbound.discover(agent.card_url, agent.token, expected_card_url=agent.endpoint))
    assert not agent.calls
    agent.redirect = True
    with pytest.raises(outbound.WireError):
        run(outbound.discover(agent.card_url, agent.token))
    assert agent.calls == [("GET", "/card", None, True)]


def test_even_an_approved_destination_must_share_the_origin(agent, monkeypatch):
    with peer() as other:
        agent.card["supportedInterfaces"][0]["url"] = other.endpoint
        monkeypatch.setenv("AET_MCP_ENDPOINTS", f"{agent.card_url},{other.endpoint}")
        with pytest.raises(outbound.WireError, match="a2a_destination"):
            run(outbound.discover(agent.card_url, agent.token))
        assert not other.calls


@pytest.mark.parametrize("invalid", [
    {"defaultInputModes": ["image/png"]},
    {"skills": []},
    {"supportedInterfaces": [{"url": "bad", "protocolBinding": "JSONRPC", "protocolVersion": "0.3"}]},
    {"capabilities": {"extensions": [{"required": True}]}},
    {"securityRequirements": [{"schemes": {"oauth": {}}}]},
])
def test_unsupported_cards_cannot_be_used(agent, invalid):
    agent.card.update(invalid)
    with pytest.raises(outbound.WireError) as error:
        run(outbound.discover(agent.card_url))
    assert not error.value.submitted
