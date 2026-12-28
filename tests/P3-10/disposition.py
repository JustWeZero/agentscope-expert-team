"""Only authoritative, same-condition work may reach a complete answer."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/P3-06"))
from decisions import create, drive, emit, members, request, step, submit, supervisor


def exercise(state):
    create(state)
    ref = dict(origin="personal", id=state.aid, version=1)
    team = dict(
        common_conditions=["日期"],
        steps=[
            dict(key=k, candidate=ref, output_fields=["数量"]) for k in ("甲", "乙")
        ],
    )
    target = supervisor(state, ref, team=team)
    date = {"日期": "2026-12-01"}
    complete = None
    for mode in ("same", "conflict", "missing", "empty"):
        root, _ = submit(state, target)
        path = "tasks/" + root
        if mode == "empty":
            drive(state, root, dict(action="partial"))
        else:
            drive(
                state,
                root,
                dict(
                    action="delegate",
                    **step("甲", ref, inputs=date),
                    additional_steps=[step("乙", ref, inputs=date)],
                ),
                "waiting",
            )
            drive(state, root, {"conditions": date, "数量": 7})
            drive(
                state,
                root,
                {
                    "conditions": date
                    if mode == "same"
                    else {}
                    if mode == "missing"
                    else {"日期": "2026-12-02"},
                    "数量": 12,
                },
            )
            if mode == "same":
                drive(state, root, "同日多五件", resumed=True)
            else:
                drive(state, root, "错误同日比较", "waiting", resumed=True)
                drive(state, root, dict(action="partial"), epoch=3)
        view = request(state.user, path)
        assert view["state"] == (
            "done" if mode == "same" else "failed" if mode == "empty" else "partial"
        ), view
        assert view["partial"] == (mode in ("missing", "conflict"))
        assert view["failed"] == (mode == "empty")
        assert bool(view["final_result_ref"]) == (mode != "empty")
        assert bool(view["unmet_requirements"]) == (mode != "same")
        assert len(view["sources"]) == (0 if mode == "empty" else 2)
        assert view["answer"] == ("同日多五件" if mode == "same" else None)
        assert "错误同日比较" not in str(view)
        if mode != "empty":
            for pin in view["sources"] + [view["final_result_ref"]]:
                assert any(
                    item["artifact_id"] == pin["ref"]
                    and item["version"] == pin["version"]
                    for item in request(state.user, path + "/results")["items"]
                )
        if mode == "same":
            complete = (path, view["final_result_ref"]["ref"])
        emit(
            "disposition",
            variant=mode,
            state=view["state"],
            sources=len(view["sources"]),
            final=view["final_result_ref"] is not None,
            gaps=len(view["unmet_requirements"]),
        )

    from scopes import write

    write(state.user, f"agents/{state.aid}/releases/1/disable", {})
    path, event = complete
    old = request(state.user, path)
    assert old["answer"] is None and not old["final_result_ref"] and not old["sources"]
    assert all(
        item["artifact_id"] != event
        for item in request(state.user, path + "/results")["items"]
    )
    emit("withdrawn", readable_composites=0)


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    emit("PASS")
