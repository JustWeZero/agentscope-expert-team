"""X44-01. The original worker sends the job. Only the owner can renew read access."""

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/P5"))
from joint import (
    RUN,
    business,
    lab,
    members,
    model,
    request,
    rows,
    setup,
    targets,
    warehouse,
)

from app.jobs import state as jobs
from app.storage import Scope, scoped


def exercise(state, peer):
    root, _ = setup(state, peer)
    RUN(state.db, state.admin, state.gateway, state.store, root, outcome="waiting")
    op, job, status, remote, *_ = rows(state, root)[0]
    assert status == "accepted"
    db, member = state.admin, state.user
    path = f"jobs/{job}"
    info = request(member, "auth/me")
    sid, credential, version = db.execute(
        "SELECT scope_id,credential_id,credential_version FROM external_job WHERE job_id=%s",
        (job,),
    ).fetchone()
    scope = Scope(
        sid, int(info["org_id"]), int(info["workspace_id"]), int(info["principal_id"])
    )
    peer.complete(op)
    with scoped(state.db, scope):
        assert jobs.observe(
            state.db,
            job,
            "succeeded",
            {
                "id": remote,
                "operation_id": str(op),
                "state": "succeeded",
                "result": "分段" * 6000,
                "completed_at": datetime.now(UTC).isoformat(),
            },
        )
    db.execute(
        "UPDATE mcp_credential SET revoked_at=now() WHERE credential_id=%s",
        (credential,),
    )
    assert (
        request(member, path + "/result", status=409)["error"]["code"]
        == "job_reauthorization_required"
    )

    def authorize(user, token, expected):
        response = user.post(path + "/reauthorize", json={"token": token})
        assert response.status_code == expected and token not in response.text
        if expected == 409:
            assert response.json()["error"]["code"] == "job_reauthorization_required"

    authorize(state.owner, peer.token, 403)
    authorize(member, peer.rotate("another"), 409)
    token = peer.rotate("warehouse-b")
    peer.fault("mismatch")
    authorize(member, token, 409)
    peer.fault("ok")
    count = len(business(peer))
    with targets():
        authorize(member, token, 403)
    assert len(business(peer)) == count
    authorize(member, token, 204)
    request(state.owner, path + "/result", status=404)
    first = request(member, path + "/result")
    assert first["next_cursor"]
    next_page = member.get(path + "/result", params={"cursor": first["next_cursor"]})
    assert next_page.status_code == 200 and next_page.json()["text"]
    assert member.delete(path + "/authorization").status_code == 204
    for params in ({}, {"cursor": first["next_cursor"]}):
        denied = member.get(path + "/result", params=params)
        assert (
            denied.status_code == 409
            and denied.json()["error"]["code"] == "job_reauthorization_required"
        )
    assert db.execute(
        "SELECT credential_id,credential_version FROM external_job WHERE job_id=%s",
        (job,),
    ).fetchone() == (credential, version)
    assert peer.db.execute(
        "SELECT count(*) FROM jobs WHERE op=?", (str(op),)
    ).fetchone() == (1,)
    print(
        "X44-01 PASS owner_only=403 different_account=409 mismatch=409 endpoint=403 "
        "read_grant=204 other_reader=404 pages=2 revoked_cache=409 revoked_page=409 submitted=1"
    )


if __name__ == "__main__":
    logging.disable(logging.INFO)
    with (
        warehouse("jobs") as peer,
        members() as state,
        targets(peer),
        patch.object(lab.Handler, "reply", model),
    ):
        exercise(state, peer)
