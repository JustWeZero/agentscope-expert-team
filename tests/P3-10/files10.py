"""X20-01: two real editor attempts share a base, and only an explicit merge qualifies."""

from hashlib import sha256
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).parent / "inherit"))
from scenario10 import (
    Handle,
    drive,
    lab,
    release,
    request,
    step,
    submit,
    work_files,
    write,
)
from scenario07 import emit, members

TEXT = "正文待补\n附表待补"
MERGED = "正文完成\n附表完成"
NAME = "结论.txt"


def exercise(state):
    lab.dual.slot(state.admin)
    refs = []
    labels = ["正文", "附表"]
    for label in labels:
        aid, _ = release(
            state, label + "作者", kind="native", tools=[{"name": "file_edit"}]
        )
        refs.append(dict(origin="personal", id=aid, version=1))
    steps = [
        dict(
            key=key,
            candidate=ref,
            required_files=[dict(name=NAME, must_contain=MERGED.splitlines())],
        )
        for key, ref in zip(labels, refs)
    ]
    _, rid = release(
        state, "主管", kind="supervisor", candidates=refs, team=dict(steps=steps)
    )
    target = dict(mode="supervisor", resource_id=rid, version=1)
    for merge in (False, True):
        root, _ = submit(state, target)
        file = write(
            state.user,
            "files/" + root,
            dict(name=NAME, mime="text/plain", text=TEXT),
            201,
        )
        fid = file["file_id"]
        path = f"files/{root}/{fid}"
        drive(
            state,
            root,
            dict(
                action="delegate",
                **step(labels[0], refs[0]),
                additional_steps=[step(labels[1], refs[1])],
            ),
            "waiting",
        )
        dispatch = work_files.dispatch

        def with_handle(turn, scope, snapshot, pool, handle, action, args):
            value = Handle(
                owner=snapshot.owner,
                holder=turn.holder,
                epoch=str(turn.epoch),
                allocation=uuid4(),
            )
            return dispatch(
                turn, scope, snapshot, pool, value.model_dump(mode="json"), action, args
            )

        with patch.object(work_files, "dispatch", with_handle):
            for i, label in enumerate(labels, 1):
                pin = dict(
                    path=f"managed/{fid}/v1",
                    sha256=sha256(TEXT.encode()).hexdigest(),
                    line=i,
                    before=label + "待补",
                    after=label + "完成",
                )
                drive(state, root, label + "已提交", tools=[("file_edit", pin)])
        history = request(state.user, path)
        assert history["version"] == 2 and history["conflicts"] == 1, history
        assert "附表完成" in state.user.get(path + "/3/preview").raise_for_status().text
        if merge:
            result = request(
                state.user, path, dict(expected_version=2, merge_version=3, text=MERGED)
            )
            assert result["version"] == 4
            drive(state, root, "合并文件已交付", epoch=2)
        else:
            drive(state, root, "不能交付的猜测", "waiting", epoch=2)
            drive(state, root, dict(action="partial"), epoch=3)
        view = request(state.user, "tasks/" + root)
        assert len(view["sources"]) == 2, view
        final = view["final_result_ref"]
        if merge:
            assert view["state"] == "done" and not view["unmet_requirements"], view
            assert all(
                s["files"] == [dict(file_id=fid, version=4, name=NAME)]
                for s in [final, *view["sources"]]
            )
            request(state.user, path, dict(expected_version=4, text="后续独立修改"))
            assert (
                state.user.get(path + "/4/download").raise_for_status().text == MERGED
            )
            assert request(state.user, "tasks/" + root)["final_result_ref"] == final
        else:
            assert view["state"] == "partial" and not view["answer"]
            assert "未合入" in str(view["unmet_requirements"]), view
        emit(
            "file_delivery",
            merge=merge,
            conflicts=1,
            version=4 if merge else 2,
            state=view["state"],
            sources=2,
            gaps=len(view["unmet_requirements"]),
        )


if __name__ == "__main__":
    with members() as state:
        exercise(state)
    emit("PASS")
