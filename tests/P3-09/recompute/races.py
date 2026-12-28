"""Race real API replies and retire a goal during a supervisor model call."""

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from branches import (
    EARLY,
    LATE,
    branch,
    decide,
    drive,
    emit,
    evidence,
    lab,
    members,
    original,
    queue,
    recompute,
    replacements,
    rows,
    selection,
    step,
    submit,
)
from scenario07 import ask, once, reply, request, stop, write


def lose_eligibility(state, child):
    db = state.admin
    holder = lab.dual.slot(db)
    offer = queue.scan(state.db, holder)
    assert offer and offer.message.task_id == child.task_id
    query = """SELECT t.state,t.lease_epoch,t.ready_at,o.consumed_at
        FROM task t JOIN outbox o USING(scope_id,task_id,attempt_no)
        WHERE o.event_id=%s AND o.action='dispatch'"""
    args = (int(offer.message.event_id),)
    before = db.execute(query, args).fetchone()
    assert before[0] == "ready" and before[3] is None
    # Simulate the ready time falling outside the eligible interval between
    # the locked SELECT and guard_task, without changing the system clock.
    db.execute("""
        CREATE FUNCTION defer_claim() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path=pg_catalog,public,pg_temp AS $$
        BEGIN
          UPDATE public.task SET ready_at=clock_timestamp()+interval '1 minute'
            WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id;
          RETURN NEW;
        END $$;
        CREATE TRIGGER defer_claim AFTER UPDATE OF consumed_at ON outbox
        FOR EACH ROW WHEN (NEW.action='dispatch') EXECUTE FUNCTION defer_claim()""")
    try:
        assert queue.claim(state.db, holder, offer, timedelta(seconds=120)) is None
    finally:
        db.execute("DROP TRIGGER defer_claim ON outbox; DROP FUNCTION defer_claim()")
    assert db.execute(query, args).fetchone() == before
    assert db.execute("SELECT count(*) FROM active_leases").fetchone() == (0,)
    emit("claim_rolled_back", active_leases=0, dispatch_consumed=False)


def competing_replies(state, team):
    target, source, ref = team
    root, _ = submit(state, target)
    basis = branch(state, root, "甲", ref, LATE)
    action = {"action": "delegate", **step("乙", source, inputs=EARLY)}
    assert decide(state, root, action)[0] == "delegate"
    child = ask(state, root, "请补乙仓日期")
    path = f"tasks/{root}"
    user = state.user
    (question,) = request(user, path)["questions"]
    assert question["task_id"] == child.task_id
    barrier = Barrier(2, timeout=10)

    def send(body, key):
        barrier.wait()
        return user.post(path + "/replies", json=body, headers=key)

    dates = ["2026-11-28", "2026-11-29"]
    answers = [reply(question, d) for d in dates]
    keys = [once(), once()]
    with ThreadPoolExecutor(2) as workers:
        pending = [workers.submit(send, body, key) for body, key in zip(answers, keys)]
        responses = [future.result() for future in pending]
    statuses = [response.status_code for response in responses]
    assert sorted(statuses) == [200, 409], statuses
    win = statuses.index(200)
    assert (
        write(user, path + "/replies", answers[win], key=keys[win])
        == responses[win].json()
    )
    lose_eligibility(state, child)
    actual = EARLY | {"日期": dates[win]}
    resumed = drive(state, root, {"conditions": actual}, resumed=True)
    assert resumed.task_id == child.task_id and len(state.model.book) == 1
    assert dates[win] in str(state.model.book) and dates[1 - win] not in str(
        state.model.book
    )
    assert decide(state, root, recompute(basis))[0] == "recompute"
    ((old, attempt, new, inputs, readonly, _),) = replacements(state.admin, root)
    assert (old, attempt, inputs, readonly) == (int(child.task_id), 1, LATE, True)
    assert int(drive(state, root, {"conditions": LATE}).task_id) == new
    assert decide(state, root, "已核对日期。", "done")[0] == "deliver"
    assert len(rows(state, root)) == 4
    assert [v[-1] for v in evidence(state.admin, [basis, old, new])] == [1, 2, 1]
    emit(
        "concurrent",
        replies=sorted(statuses),
        resumed=1,
        loser_in_prompt=False,
        reused=1,
        replaced=1,
    )


def late_recompute(state, team):
    root, prior = original(state, team, True)
    db = state.admin
    before = evidence(db, prior)
    parent = rows(state, root)[0][0]
    old_epoch = db.execute(
        "SELECT lease_epoch FROM task WHERE task_id=%s", (parent,)
    ).fetchone()[0]
    path = f"tasks/{root}"
    send = lab.original_chat
    completed = Future()

    def change_goal(*args):
        view = request(state.user, path)
        revise = next(
            item for item in view["allowed_actions"] if item["command"] == "revise"
        )
        change = revise | {"message": "只核查下月进度"}
        key = once()
        receipt = write(state.user, path + "/revise", change, key=key)
        try:
            send(*args)
            sent = True
        except ConnectionError:
            sent = False
        completed.set_result((receipt, change, key, sent))

    with patch.object(lab, "original_chat", change_goal):
        drive(state, root, recompute(prior[0]), "lost", epoch=old_epoch + 1)
    receipt, change, key, sent = completed.result(timeout=10)
    assert receipt == write(state.user, path + "/revise", change, key=key)
    current = request(state.user, path)
    assert current["revision_no"] == 2 and not current["answer"]
    status = rows(state, root)
    assert status[:-1] == [(parent, "cancelled"), *((tid, "done") for tid in prior)]
    assert status[-1][1] == "ready"
    assert not replacements(db, root) and evidence(db, prior) == before
    assert db.execute(
        "SELECT count(*) FROM supervisor_decision WHERE task_id=%s AND action='recompute'",
        (parent,),
    ).fetchone() == (0,)
    assert db.execute(
        """SELECT t.revision_no,t.task_id FROM outbox o JOIN task t USING(scope_id,task_id)
                         WHERE t.root_id=%s AND o.action='dispatch' AND o.consumed_at IS NULL""",
        (int(root),),
    ).fetchall() == [(2, status[-1][0])]
    assert db.execute("SELECT count(*) FROM active_leases").fetchone() == (0,)
    stop(state, root, status[-1][0], "all")
    emit(
        "late_recompute",
        response_sent=sent,
        old_decisions=0,
        replacements=0,
        original_results=len(before),
        revision=2,
        dispatches=1,
        stale_leases=0,
    )


if __name__ == "__main__":
    with members() as state:
        team = selection(state)
        competing_replies(state, team)
        late_recompute(state, team)
    emit("PASS")
