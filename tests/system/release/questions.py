"""Repeat the two-MCP-question assertions with an offline supervisor fixture."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/e2e/external"))
import mixed_questions as scenario
from decisions import step
from warehouses import lab, model


def exercise():
    selected = {}
    release = scenario.release
    send = lab.original_chat

    def capture(*args, **kwargs):
        result = release(*args, **kwargs)
        selected.update(origin="shared", id=result[0], version=1)
        return result

    def delegate(handler, generation, text, call, stream):
        answer = dict(
            action="delegate",
            **step("乙仓一单", selected, inputs={}),
            additional_steps=[step("乙仓二单", selected, inputs={})],
        )
        send(handler, generation, json.dumps(answer, ensure_ascii=False), None, stream)

    with (
        scenario.members() as state,
        scenario.warehouse("jobs") as peer,
        scenario.targets(peer),
        patch.object(scenario, "release", capture),
        model(state, selected),
        patch.object(lab, "original_chat", delegate),
    ):
        lab.dual.slot(state.admin)
        scenario.check(state, peer)


if __name__ == "__main__":
    exercise()
