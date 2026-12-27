"""Controlled long result and read-revocation fixture, with real Runner call identities."""

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-23/server")]
from dual import SCOPE, emit, session

from app.storage import scoped
from app.tools.results import disclose, persist

SENTINEL = "DO-NOT-EXPOSE-31189"
LOG = ("只读日志记录\n" * 2500) + "\nsecret=" + SENTINEL + "\n受控尾段-2873"


def install(admin, db, root_id):
    rows = admin.execute(
        """SELECT x.task_id,x.call_id FROM tool_call x JOIN task t USING(scope_id,task_id)
           WHERE t.root_id=%s ORDER BY step_no""",
        (root_id,),
    ).fetchall()
    assert len(rows) == 2
    with scoped(db, SCOPE):
        for (task, call), data in zip(
            rows,
            (
                {"value": LOG},
                {"error": "tool_error", "debug": SENTINEL},
            ),
            strict=True,
        ):
            persist(
                SimpleNamespace(db=db, key=(1, task, 1)),
                SimpleNamespace(id=call, name="read_record"),
                disclose(data, public=True),
            )


def revoke(admin):
    assert admin.execute(
        "UPDATE preset_tool SET revoked_at=clock_timestamp() WHERE revoked_at IS NULL"
    ).rowcount


def check():
    with session() as (_, _, user, admin, _store, db, model, run):
        result = user.post(
            "tasks",
            headers={"Idempotency-Key": "details"},
            json={
                "command": "submit",
                "message": "核对日志。",
                "resource_id": str(model.expert.resource_id),
                "version": model.expert.version,
            },
        )
        assert result.status_code == 200
        root = result.json()["root_id"]
        run()
        install(admin, db, root)
        path = f"tasks/{root}"
        snapshot = user.get(path)
        assert snapshot.status_code == 200, snapshot.text
        items = [
            a["tool"]
            for a in snapshot.json()["activity"]
            if a["kind"] == "tool.finished"
        ]
        assert (
            items[0]["truncated"] and items[0]["detail"] and items[0]["status"] == "ok"
        )
        assert items[1]["error"] == "tool_error" and items[1]["status"] == "error"
        assert (
            SENTINEL not in snapshot.text
            and SENTINEL not in user.get(path + "/events").text
        )
        params = items[0]["result_ref"].copy()
        ref = params.pop("ref")
        assert params.pop("root_id") == root
        target = f"{path}/results/{ref}"
        tail = user.get(target, params=params | {"offset": -80, "limit": 80})
        assert tail.status_code == 200, tail.text
        assert (
            tail.json()["text"].endswith("受控尾段-2873") and SENTINEL not in tail.text
        )
        assert user.get(target, params=params | {"limit": 16385}).status_code == 422
        for field in ("task_id", "revision_no", "attempt_no", "version"):
            assert user.get(target, params=params | {field: 333}).status_code == 404
        revoke(admin)
        assert user.get(target, params=params).status_code == 404
        assert ref not in user.get(path).text
        emit(
            "PASS",
            chars=tail.json()["total"],
            revoked=True,
            wrong_keys=4,
            secret_visible=False,
        )


if __name__ == "__main__":
    check()
