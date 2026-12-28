from uuid import NAMESPACE_URL, uuid5

from app.connectors import capabilities, catalog, security
from app.storage import scoped

from . import outbound


def handle(db, oid):
    return db.execute(
        """SELECT remote_task,remote_context FROM a2a_exchange
           WHERE operation_id=%s ORDER BY ordinal DESC LIMIT 1""", (oid,)
    ).fetchone()


async def inspect(auth, scope, cap, remote, authorize, *, cancel=False):
    if not remote or not all(remote):
        raise capabilities.ResultUnknown()
    card = cap.report["card"]
    try:
        if await outbound.discover(card["card_url"], binding=card["binding"], timeout=cap.timeout) != card:
            raise capabilities.CapabilityDenied()
        with scoped(auth, scope):
            if cancel and capabilities.resolve(auth, scope, cap.ref) != cap:
                raise capabilities.CapabilityDenied()
            _, secret = security._read(auth, scope, security.target(cap.endpoint), cap.credential_id,
                                       cap.credential_version, cap.ref.origin == "shared")
        token = secret.get_secret_value() if card["auth"] == "bearer" else None
        args = dict(task_id=remote[0], context_id=remote[1], timeout=cap.timeout)
        if cancel:
            def stop():
                with scoped(auth, scope):
                    catalog.resolve(auth, scope, cap.ref)
                authorize()

            result = await outbound.cancel(card, token, **args, authorize=stop)
        else:
            authorize()
            result = await outbound.get_task(card, token, **args)
            authorize()
    except outbound.WireError:
        raise capabilities.ResultUnknown() from None
    state = {"completed": "succeeded", "failed": "failed", "rejected": "failed",
             "canceled": "remote_cancelled"}.get(result.state, "accepted")
    return state, None if state == "accepted" else uuid5(NAMESPACE_URL, repr((cap.ref, remote, state)))
