"""Typed, unambiguous scalar selection and reported shared conditions."""

import pytest
from pydantic import ValidationError

from app.identity import Rejected
from app.results.selection import Pick, scalar
from app.team.batch import Batch
from app.team.batch.plan import Prior, resolve_steps
from app.team.replan import adopted
from contracts.agents import AgentContent, AgentOptions, ResourceRef, TeamPolicy


def pick(path, kind):
    return Pick(task_id="8", attempt_no=1, pointer=path, type=kind)


@pytest.mark.parametrize(
    "doc,path,kind,expected",
    [
        ("0001", "", "string", "0001"),
        ({"a/b": [{"~1": 0}]}, "/a~1b/0/~01", "integer", 0),
        ({"": False}, "/", "boolean", False),
        ([25.75], "/0", "number", 25.75),
    ],
)
def test_scalar(doc, path, kind, expected):
    value = scalar(doc, pick(path, kind))
    assert type(value) is type(expected) and value == expected


@pytest.mark.parametrize(
    "doc,path,kind",
    [
        ({"x": False}, "/x", "integer"),
        ({"x": True}, "/x", "number"),
        ({"x": 0}, "/x", "boolean"),
        ({"x": 1.0}, "/x", "integer"),
        ([1], "/01", "integer"),
        ([1], "/-", "number"),
        ({}, "/absent", "number"),
        ({"~2": 2}, "/~2", "number"),
        ({"x": None}, "/x", "string"),
        ({"x": []}, "/x", "string"),
        ({}, "", "string"),
        ({"x": "ok"}, "x", "string"),
    ],
)
def test_reject_wrong_scalar_or_path(doc, path, kind):
    with pytest.raises(Rejected) as error:
        scalar(doc, pick(path, kind))
    assert error.value.status == 422


def test_pick_requires_a_current_delivered_attempt_and_reason():
    ref = ResourceRef(origin="personal", id="1", version=1)
    doc = AgentContent(name="主管", candidates=[ref], team=TeamPolicy())
    options = AgentOptions(candidates=[{"ref": ref, "kind": "native", "label": "专家"}])
    authority = doc, options, {ref: (1, 1)}
    old = Prior(8, 1, "来源", "done", ref, True, True)
    step = Batch(
        action_id="check",
        revision_no=1,
        attempt_no=1,
        stop_epoch="0",
        key="复核",
        candidate=ref,
        instruction="核对",
        inputs={"n": pick("/x", "number")},
    )
    with pytest.raises(Rejected) as error:
        resolve_steps(step, authority, {8: old})
    assert error.value.code == "reason_required"
    step = step.model_copy(update={"reason": "核对上游数据"})
    with pytest.raises(Rejected) as error:
        resolve_steps(step, authority, {8: old})
    assert error.value.code == "source_unavailable"
    with pytest.raises(ValidationError):
        Batch.model_validate(
            step.model_dump()
            | {"inputs": {"n": pick("/x", "number").model_dump() | {"scope_id": "2"}}}
        )


@pytest.mark.parametrize(
    "missing",
    [
        {},
        {"conditions": None},
        {"conditions": {"日期": None}},
        {"conditions": {"日期": "  "}},
        {"日期": "旧值"},
    ],
)
def test_declared_defaults_cannot_replace_evidence(missing):
    assert adopted({"日期": "预设", "独有": 0}, missing, ["日期"]) == {
        "日期": None,
        "独有": 0,
    }
