"""Match every sandbox file operation to the active handle and checkpoint."""

import base64
import json
import re
from hashlib import sha256

from app.checkpoints.payload import validate_path
from app.sandbox import Handle, Owner
from app.tools import Denied, managed


def _verified(handle, turn, scope, snapshot):
    value = Handle.model_validate_json(json.dumps(handle))
    owner = snapshot.owner
    expected = Owner.from_dispatch(
        turn.msg,
        org_id=str(scope.org_id),
        workspace_id=str(scope.workspace_id),
        principal_id=str(scope.principal_id),
        conversation_id=owner.conversation_id,
        instance_id=owner.instance_id,
    )
    if (
        owner != expected
        or owner != value.owner
        or value.holder != turn.holder
        or int(value.epoch) != turn.epoch
    ):
        raise Denied


def dispatch(turn, scope, snapshot, pool, handle, action, args):
    _verified(handle, turn, scope, snapshot)
    files = snapshot.files
    if action == "file_list":
        result = pool.call("files", handle=handle, operation="list")
        expected = []
        for path in sorted(files):
            pin = snapshot.file_version(path)
            expected.append({"path": path, "sha256": pin.sha256, "bytes": pin.size})
        if sorted(result["files"], key=lambda x: x["path"]) != expected:
            raise Denied
        if snapshot.state is not None:
            (pending,) = snapshot.state.pending
            expected.extend(managed.listing(turn, scope, pending))
        return {"files": expected}
    validate_path(args.path)
    if args.path.startswith("managed/") and snapshot.state is not None:
        (pending,) = snapshot.state.pending
        return managed.dispatch(turn, scope, pending, action, args)
    if args.path not in files:
        raise Denied
    pin = snapshot.file_version(args.path)
    raw = files[args.path]
    if (
        pin.owner != snapshot.owner
        or len(raw) != pin.size
        or sha256(raw).hexdigest() != pin.sha256
    ):
        raise Denied
    if args.sha256 != pin.sha256:
        return {"status": "conflict"}
    op = action.removeprefix("file_")
    if op not in ("read", "search", "command", "edit"):
        raise Denied
    result = pool.call("files", handle=handle, operation=op, **args.model_dump())
    if result.get("status") == "conflict":
        return {"status": "conflict"}
    if op in ("read", "search") and result.get("sha256") != pin.sha256:
        raise Denied
    if op == "command" and result.get("output"):
        output = result["output"]
        path = output["path"]
        if not re.fullmatch(r"result-[a-f0-9]{32}\.txt", path) or path in files:
            raise Denied
        data = base64.b64decode(
            pool.call("read", handle=handle, path=path), validate=True
        )
        if output != {
            "path": path,
            "sha256": sha256(data).hexdigest(),
            "bytes": len(data),
        }:
            raise Denied
        turn.files = {**files, path: data}
    if op == "edit":
        lines = raw.decode("utf8").splitlines(keepends=True)
        if not 1 <= args.line <= len(lines):
            raise Denied
        original = lines[args.line - 1]
        if original.rstrip("\r\n") != args.before:
            raise Denied
        lines[args.line - 1] = args.after + original[len(args.before) :]
        expected = "".join(lines).encode()
        if result != {"sha256": sha256(expected).hexdigest(), "bytes": len(expected)}:
            raise Denied
        actual = pool.call("read", handle=handle, path=args.path)
        if base64.b64decode(actual, validate=True) != expected:
            raise Denied
        turn.files = {**files, args.path: expected}
    return result
