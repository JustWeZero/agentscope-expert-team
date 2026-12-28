"""A2A 1.0 Agent Card projection. Only the selected interface can be called."""

import json
from hashlib import sha256
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .transport import WireError, decode, request, site_for

Label = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")]
Description = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]+$")]
Mode = Annotated[str, Field(max_length=128, pattern=r"^[\w.+-]+/[\w.+-]+$")]
Modes = Annotated[list[Mode], Field(min_length=1, max_length=32)]
TEXT = ("text/plain", "text/markdown")


class Interface(BaseModel):
    url: str
    protocolBinding: str
    protocolVersion: str
    tenant: str = ""


class Capabilities(BaseModel):
    streaming: bool = False
    extensions: list[dict] = []


class Skill(BaseModel):
    id: Annotated[str, Field(pattern=r"^[\w.:-]{1,128}$")]
    name: Label
    description: Description
    tags: list[Label] = Field(max_length=32)
    inputModes: Modes | None = None
    outputModes: Modes | None = None
    securityRequirements: list[dict] = []
    security: list[dict] = []


class Card(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: Label
    version: Label
    description: Description
    supportedInterfaces: list[Interface] = Field(min_length=1, max_length=32)
    capabilities: Capabilities
    securitySchemes: dict[str, dict] = {}
    securityRequirements: list[dict] = []
    security: list[dict] = []
    defaultInputModes: Modes
    defaultOutputModes: Modes
    skills: list[Skill] = Field(min_length=1, max_length=64)

    def auth(self, owner):
        if owner.security:
            raise WireError("a2a_auth")
        if not owner.securityRequirements:
            return "none"
        for requirement in owner.securityRequirements:
            schemes = requirement.get("schemes")
            if isinstance(schemes, dict) and len(schemes) == 1:
                name, scopes = next(iter(schemes.items()))
                scheme = self.securitySchemes.get(name, {})
                http = scheme.get("httpAuthSecurityScheme")
                if (isinstance(http, dict) and len(scheme) == 1 and scopes in ({}, {"list": []})
                        and str(http.get("scheme")).lower() == "bearer"):
                    return "bearer"
        raise WireError("a2a_auth")


async def discover(card_url: str, token: str | None = None, *, binding: str | None = None,
                   timeout=10, expected_card_url: str | None = None) -> dict:
    if expected_card_url is not None and expected_card_url != card_url:
        raise WireError("a2a_destination")
    site = site_for(card_url)
    async with request(site, token, timeout=timeout) as response:
        data = decode(await response.aread(), token)
    try:
        card = Card.model_validate(data, strict=True)
    except ValidationError:
        raise WireError("a2a_card") from None
    interface = next((item for item in card.supportedInterfaces
                      if item.protocolVersion == "1.0" and item.protocolBinding in ("JSONRPC", "HTTP+JSON")
                      and binding in (None, item.protocolBinding) and not item.tenant), None)
    if interface is None or any(ext.get("required") for ext in card.capabilities.extensions):
        raise WireError("a2a_interface")
    endpoint = site_for(interface.url)
    if (site.url.scheme, site.url.netloc) != (endpoint.url.scheme, endpoint.url.netloc):
        raise WireError("a2a_destination")
    auth = card.auth(card)
    skills = {}
    for skill in card.skills:
        if skill.id in skills or not skill.name.strip() or not skill.description.strip():
            raise WireError("a2a_card")
        if card.auth(skill) == "bearer":
            auth = "bearer"
        inputs = skill.inputModes or card.defaultInputModes
        outputs = skill.outputModes or card.defaultOutputModes
        if not set(inputs).intersection(TEXT) or not set(outputs).intersection(TEXT):
            raise WireError("a2a_modes")
        skills[skill.id] = dict(name=skill.name, description=skill.description, tags=skill.tags,
                                input_modes=inputs, output_modes=outputs)
    fingerprint = sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return dict(name=card.name, description=card.description, version=card.version, auth=auth,
                protocol_version=interface.protocolVersion, binding=interface.protocolBinding,
                endpoint=interface.url, endpoint_fingerprint=endpoint.fingerprint, card_url=card_url,
                streaming=card.capabilities.streaming, fingerprint=fingerprint, skills=skills,
                input_modes=card.defaultInputModes, output_modes=card.defaultOutputModes)
