"""An invalid proposal consumes one decision. The third seals exactly one failure."""

from decisions import create, drive, emit, members, rows, submit, supervisor


with members() as state:
    create(state)
    ref = dict(origin="personal", id=state.aid, version=1)
    root, _ = submit(state, supervisor(state, ref, team={"mode": "autonomous"}))
    drive(state, root, '{"action":"delegate"}', "waiting")
    drive(state, root, '{"action":"delegate",', "waiting", resumed=True)
    drive(state, root, dict(action="wait"), "budget_exhausted", epoch=3)
    assert [s for _, s in rows(state, root)] == ["failed"]
    assert state.admin.execute(
        "SELECT failure FROM expert_output WHERE failure IS NOT NULL"
    ).fetchall() == [("budget_exhausted",)]
    emit("exhaustion", failed=1, redelivery=0, status="PASS")
