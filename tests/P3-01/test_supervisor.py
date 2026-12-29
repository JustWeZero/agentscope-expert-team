from dataclasses import replace

import pytest
from pydantic import ValidationError

from app.identity import Rejected
from app.team.policy import Evidence, assess, authorize, validate_release
from contracts.agents import (
    AgentContent,
    AgentOptions,
    CreateAgent,
    ResourceRef,
    TeamBudget,
    TeamPolicy,
    TeamStep,
)


one, two = [ResourceRef(origin="shared", id=i, version=1) for i in ("1", "2")]
options = AgentOptions(
    candidates=[
        dict(label="一", ref=one, kind="native", tool_names=["calculate"]),
        dict(label="二", ref=two, kind="native"),
    ]
)
start = TeamStep(key="collect", candidate=one, required=False, allowed_tools=[])
finish = TeamStep(
    key="compare",
    candidate=two,
    depends_on=["collect"],
    input_fields=["site"],
    output_fields=["difference"],
    required_files=[dict(name="report.txt", must_contain=["source", "value"])],
)
content = AgentContent(
    name="compare",
    candidates=[one, two],
    team=TeamPolicy(steps=[start, finish], common_conditions=["sku"]),
)
facts = {
    "collect": Evidence(one, {"sku": "0005"}, {}),
    "compare": Evidence(
        two,
        {"sku": "0005", "site": 0},
        {"difference": False},
        {"report.txt": "source a value 0"},
    ),
}


def test_legacy_hash_and_default():
    legacy = AgentContent(name="old", candidates=[one])
    assert "team" not in legacy.model_dump(mode="json")
    with pytest.raises(Rejected, match="只读"):
        authorize(legacy, options, "collect", one, set(), {})
    body = CreateAgent(kind="supervisor", name="new")
    assert "team" not in body.model_dump()
    assert body.new_content().team.mode == "autonomous"
    assert CreateAgent(kind="native", name="n").new_content().team is None
    with pytest.raises(ValidationError):
        CreateAgent(kind="native", name="n", team=TeamPolicy())


def test_graph_and_version():
    for steps in (
        [finish],
        [finish, finish],
        [start.model_copy(update={"depends_on": ["compare"]}), finish],
    ):
        with pytest.raises(ValidationError):
            TeamPolicy(steps=steps)
    with pytest.raises(ValidationError):
        AgentContent(name="outside", candidates=[one], team=content.team)
    with pytest.raises(ValidationError):
        TeamStep(key="draft", candidate=dict(origin="personal", id="1", version=None))
    with pytest.raises(ValidationError):
        TeamBudget(retries=4)


def test_team_plan_can_span_multiple_batches():
    steps = [TeamStep(key=f"step-{n}", candidate=one) for n in range(40)]
    assert TeamPolicy(steps=steps).steps == steps


def test_fixed_team_policy_applies_to_legacy_releases():
    legacy = TeamBudget(parallel=32, depth=8, attempt_seconds=1, active_seconds=2)
    assert legacy == TeamBudget(parallel=1, depth=2) == TeamBudget()
    assert legacy.model_dump() == {
        "parallel": 4, "depth": 1, "per_expert": 8, "retries": 3, "queue_seconds": 900
    }


def test_dispatch_must_match_policy():
    validate_release(content, options)
    first = authorize(content, options, "collect", one, set(), {"sku": "0"})
    assert first.allowed_tools == []
    args = ("compare", two, {"collect"}, facts["compare"].inputs)
    assert authorize(content, options, *args) == finish
    for proposal in (
        ("other", one, set(), {}),
        ("collect", two, set(), {}),
        ("compare", two, set(), args[-1]),
        ("compare", two.model_copy(update={"version": 2}), *args[2:]),
        ("compare", two, {"collect"}, {"site": 0}),
        (*args, TeamBudget(per_expert=9)),
    ):
        with pytest.raises(Rejected):
            authorize(content, options, *proposal)
    with pytest.raises(Rejected):
        authorize(content, AgentOptions(), *args)
    with pytest.raises(Rejected):
        validate_release(
            AgentContent(
                name="bad",
                candidates=[one],
                team=TeamPolicy(
                    steps=[start.model_copy(update={"allowed_tools": ["write"]})]
                ),
            ),
            options,
        )


def test_assess_enforces_transitive_closure_and_typed_conditions():
    assert not assess(content, options, facts)
    assert len(assess(content, AgentOptions(), facts)) == 2
    for key in facts:
        assert assess(content, options, {key: facts[key]})
    for invalid in [
        replace(facts["compare"], candidate=one),
        replace(facts["compare"], inputs={"site": 0, "sku": 5}),
        replace(facts["compare"], outputs={"difference": None}),
        replace(facts["compare"], files={"report.txt": "value"}),
        replace(facts["compare"], files={}),
    ]:
        assert assess(content, options, facts | {"compare": invalid})
    mixed = {
        k: replace(v, inputs={**v.inputs, "sku": i})
        for (k, v), i in zip(facts.items(), (0, False))
    }
    assert assess(content, options, mixed) == ["compare 的共同条件「sku」不一致"]


def test_open_plan_still_rechecks_each_candidate():
    doc = AgentContent(name="free", candidates=[one], team=TeamPolicy())
    assert not assess(doc, options, {"collect": facts["collect"]})
    assert assess(doc, options, facts)
    assert assess(doc, AgentOptions(), {"collect": facts["collect"]})
