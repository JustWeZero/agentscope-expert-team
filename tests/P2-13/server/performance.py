"""Same authenticated one-turn snapshot before and after adding the usage report."""

import sys
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P2-14/server")]
from scopes import chat, emit, lab, members, request


def answer(self, generation, _text, _call, stream):
    assert self.authorized()
    lab.original_chat(self, generation, chat.ANSWER, None, stream)


def totals(prompt, completion, *, cached=None, reasoning=None, estimated=False):
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "prompt_tokens_details": {"cached_tokens": cached},
        "completion_tokens_details": {"reasoning_tokens": reasoning},
        "estimated": estimated,
    }


def reported(usage):
    send = lab.Handler.send

    def frame(self, value, **kwargs):
        if any(row.get("finish_reason") for row in value.get("choices", [])):
            data = usage() if callable(usage) else usage
            if data is not None:
                value["usage"] = data
        send(self, value, **kwargs)

    return patch.object(lab.Handler, "send", frame)


def setup(state):
    _, rid = chat.bind(state.user, state.model_ref)
    selection = {"resource_id": str(rid), "version": 1, "mode": "chat"}
    with (
        patch.object(lab.Handler, "chat", answer),
        reported(totals(15, 8, cached=0, reasoning=3)),
    ):
        return chat.run(state, chat.command(state.user, selection))


def run():
    baseline = "--baseline" in sys.argv
    with members() as state:
        root = setup(state)["root_id"]
        task = "tasks/" + root
        checks = [("snapshot", state.user, task)]
        if not baseline:
            checks += [
                ("usage", state.user, "usage?root_id=" + root),
                ("workspace", state.owner, "usage/shared"),
            ]
        for key, user, path in checks:
            samples = []
            for _ in range(5):
                start = perf_counter()
                value = request(user, path)
                samples.append(round((perf_counter() - start) * 1000, 2))
                if key == "snapshot":
                    assert value["answer"] == chat.ANSWER
                else:
                    assert value["total"]["calls"] == 1
                    assert value["total"]["input_tokens"] == 15
            emit(
                "timing",
                baseline=baseline,
                view=key,
                ms=samples,
                median_ms=median(samples),
            )
        assert len(state.model.book) == 1
        assert state.admin.execute(
            "SELECT count(*),count(DISTINCT request_id),sum(input_tokens) FROM model_call"
        ).fetchone() == (1, 1, 15)
        emit("PASS", duplicates=0, extra_http=0)


if __name__ == "__main__":
    run()
