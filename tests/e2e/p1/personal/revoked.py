"""Prove the runner needs no injected personal key and cached execution fails closed."""

import asyncio
from types import SimpleNamespace

from scenario import check, emit, fixture, post, run, submit
from app.models.broker import Broker
from app.models.gateway import Gateway
from app.runner import execute
from app.scheduler import queue
from app.storage import scoped


with fixture() as state:
    cached = state.gateway
    state.gateway = Gateway(Broker("live", []))
    run(state, submit(state, 1))
    check(state)
    assert state.db.execute(
        "SELECT has_table_privilege(current_user,'model_release','SELECT')"
    ).fetchone() == (False,)
    ticket = submit(state, 1)
    holder = ticket.holder
    binding = (state.expert.binding_ref,)
    query = "SELECT id, version FROM bound_personal_model(%s)"
    with queue.execution(state.db, holder, ticket) as scope:
        model, version = state.db.execute(query, binding).fetchone()
    assert (
        post(state.user, f"models/{model}/disable", dict(version=version))["status"]
        == "disabled"
    )
    with scoped(state.db, scope):
        assert state.db.execute(query, binding).fetchall() == []
    result = asyncio.run(
        execute(SimpleNamespace(holder=holder), state.db, cached, state.store, ticket)
    )
    assert result == "authorization_changed", result
    assert not state.model.book and not state.numbers
    assert state.admin.execute(
        "SELECT count(*) FROM model_call WHERE task_id=%s", (state.task_id,)
    ).fetchone() == (0,)
    emit("disabled", cached_gateway=result, model_requests=0, mcp_requests=0)
emit("PASS")
