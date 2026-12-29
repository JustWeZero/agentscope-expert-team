"""Pure proposal checks before the transactional admission path."""

import json

from pydantic import ValidationError

from app.identity import Rejected
from app.team.batch import Batch
from app.team.batch.plan import Prior, resolve_steps
from contracts.agents import (
    AgentContent,
    AgentOptions,
    ResourceRef,
    TeamPolicy,
    TeamStep,
)

REF = ResourceRef(origin="preset", id="42", version=1)
BASE = {"action_id": "first", "attempt_no": 1, "revision_no": 1, "stop_epoch": "0"}
PIN = {"task_id": "8", "attempt_no": 1}


def proposal(name, **extras):
    return {"key": name, "candidate": REF, "instruction": "按指定条件处理", **extras}


def authority(steps=None):
    content = AgentContent(
        name="主管", candidates=[REF], team=TeamPolicy(steps=steps or [])
    )
    options = AgentOptions(candidates=[{"ref": REF, "label": "核对", "kind": "native"}])
    return content, options, {REF: (42, 1)}


def validate(*steps, prior=None, definitions=None):
    batch = Batch.model_validate(
        {**BASE, **steps[0], "additional_steps": list(steps[1:])}
    )
    return resolve_steps(batch, authority(definitions), prior or {})


def rejected(code, *steps, **options):
    try:
        validate(*steps, **options)
    except Rejected as exc:
        assert exc.code == code, (exc.code, code)
    except ValidationError:
        assert code == "schema"
    else:
        raise AssertionError(code)


def main():
    a = proposal("A", writes=["账本"])
    b = proposal("B", submit_after=[{"index": 1}], writes=["账本"])
    c = proposal("C", start_after=[{"index": 2}])
    assert len(validate(a, b, c)) == 3
    long_plan = [proposal(f"step-{n}") for n in range(39)]
    assert len(validate(*long_plan, proposal("final", start_after=[{"index": 39}]))) == 40
    assert len(validate(proposal("A", inputs={"金额": 0, "跳过": False}))) == 1
    rejected("invalid_input", proposal("A", inputs={"无效": " "}))
    rejected("schema", proposal("A", inputs={"无效": [1]}))
    rejected("dependency_cycle", a | {"start_after": [{"index": 3}]}, b, c)
    rejected("unknown_step", a | {"start_after": [{"index": 2}]})
    rejected("duplicate_step", a, a)
    rejected("write_conflict", a, b | {"submit_after": []})
    rejected("schema", a | {"submit_after": [PIN, PIN]})
    rejected("stale_predecessor", a | {"start_after": [PIN]})
    old = {8: Prior(8, 1, "prior", "failed", REF, True, True)}
    rejected("failed_predecessor", a | {"start_after": [PIN]}, prior=old)
    rejected("invalid_replacement", a | {"replaces": PIN}, prior=old)
    replacement = proposal("prior", replaces=PIN)
    assert validate(replacement, prior=old)[0].permission.read_only
    rejected("write_forbidden", replacement | {"writes": ["账本"]}, prior=old)
    rejected(
        "invalid_replacement",
        replacement,
        prior={8: Prior(8, 1, "prior", "failed", REF, False, True)},
    )
    assigned = validate(
        a,
        b,
        definitions=[
            TeamStep(key="A", candidate=REF),
            TeamStep(key="B", candidate=REF, depends_on=["A"]),
        ],
    )
    assert assigned[1].prerequisites == {-1: "start_after"}
    print(
        json.dumps(
            {
                "status": "PASS",
                "cycles": "denied",
                "simultaneous_write": "denied",
                "replacement": "read_only",
                "published_prerequisite": "start_after",
            }
        )
    )


if __name__ == "__main__":
    main()
