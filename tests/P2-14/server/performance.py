"""Equal-size editor comparisons. Search includes fetching and filtering the real catalog."""

from statistics import median
from time import perf_counter

from scopes import API, chat, emit, members, request, write


def compare(user, path, model):
    ids = []
    for n in range(5):
        agent = write(
            user,
            path,
            {
                "kind": "native",
                "name": f"文档分析 {n}",
                "model": model,
                "tools": [{"name": "calculate"}],
            },
            201,
        )
        ids.append(agent["id"])
    measurements = {"open": [], "publish": [], "search": []}
    for index, aid in enumerate(ids):
        base = f"{path}/{aid}"
        start = perf_counter()
        draft = user.get(base + "/draft").raise_for_status()
        assert draft.json()["content"]["name"] == f"文档分析 {index}"
        measurements["open"].append(round((perf_counter() - start) * 1000, 2))
        start = perf_counter()
        result = write(
            user, base + "/releases", {"name": "正式"}, tag=draft.headers["etag"]
        )
        assert result["revision"] == 2
        measurements["publish"].append(round((perf_counter() - start) * 1000, 2))
    for index, aid in enumerate(ids):
        start = perf_counter()
        catalog = request(user, path)
        hits = [i for i in catalog["items"] if f"分析 {index}" in i["name"]]
        assert (
            len(catalog["items"]) == 10
            and len(hits) == 2
            and {i["id"] for i in hits} == {aid}
        )
        measurements["search"].append(round((perf_counter() - start) * 1000, 2))
    emit(
        "timings",
        origin=model["origin"],
        items=10,
        ms=measurements,
        median_ms={k: median(v) for k, v in measurements.items()},
    )
    return measurements


def main():
    with members() as state:
        user = state.owner
        personal = next(
            item["workspace_id"]
            for item in request(user, "auth/me")["workspaces"]
            if item["kind"] == "personal"
        )
        request(user, "auth/workspace", {"workspace_id": personal})
        model = chat.publish_model(user, state.model, "models", "chat", True)
        private = compare(user, "agents", model)
        request(user, "auth/workspace", {"workspace_id": state.public})
        shared = compare(user, API, state.model_ref)
        for table in ("agent_publication", "space_agent_publication"):
            row = state.admin.execute(
                f"SELECT count(*),count(DISTINCT (agent_id,source_revision)) FROM {table}"
            ).fetchone()
            assert row == (5, 5)
        emit(
            "ratio",
            workspace_to_personal={
                k: round(median(shared[k]) / median(private[k]), 3) for k in private
            },
            duplicates=0,
        )
    emit("PASS")


if __name__ == "__main__":
    main()
