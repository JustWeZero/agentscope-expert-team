"""Verify authoritative publication, byte boundaries and revocation against real tasks."""

import json
import sys
from time import perf_counter
from statistics import median
from pathlib import Path
from unittest.mock import patch
from playwright.sync_api import sync_playwright, expect

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P2-07/server"))
from versions import chat, lab, environment, request, emit


def report(kind):
    return json.dumps(
        {
            "kind": kind,
            "version": 1,
            "columns": ["渠道", "金额（万元）"],
            "rows": [["铁路", 120], ["公路", 50], ["航空", 80]],
        },
        ensure_ascii=False,
    )


def turn(state, selection, answer):
    def respond(self, generation, _text, _call, stream):
        assert self.authorized()
        lab.original_chat(self, generation, answer, None, stream)

    with (
        patch.object(lab.Handler, "chat", respond),
        patch.object(chat, "ANSWER", answer),
    ):
        return chat.run(
            state, chat.command(state.user, selection, "把各渠道营业收入按万元列示。")
        )


def inspect_page(state, receipt, name, answer, expected):
    out = HERE / ".runtime" / name
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1180, "height": 760})
        page.context.add_cookies(
            [
                dict(name=c.name, value=c.value, url=state.url, httpOnly=True)
                for c in state.user.cookies.jar
            ]
        )
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(state.url + "/?task=" + receipt["root_id"])
        timings = []
        for _ in range(3):
            t0 = perf_counter()
            page.get_by_role("button", name="成果与来源", exact=True).last.click()
            dialog = page.get_by_role("dialog", name="成果与来源")
            expect(dialog.get_by_text("铁路", exact=True)).to_be_visible()
            expect(dialog.get_by_text("记录.txt", exact=True)).to_be_visible()
            expect(dialog.get_by_text("未核实", exact=True)).to_be_visible()
            expect(
                dialog.get_by_text("事件 #" + expected["artifact_id"], exact=False)
            ).to_be_visible()
            if expected["kind"] == "bar":
                expect(dialog.get_by_role("figure")).to_be_visible()
            else:
                expect(dialog.get_by_role("table")).to_be_visible()
            timings.append(round((perf_counter() - t0) * 1000, 2))
            dialog.screenshot(path=out / (expected["kind"] + ".png"))
            with page.expect_download() as saved:
                dialog.get_by_role("button", name="导出原文").click()
            assert saved.value.path().read_text("utf8") == answer
            dialog.get_by_role("button", name="关闭成果").click()
        assert not errors, errors
        return timings


def main(name=None):
    with environment() as state:
        target, model = chat.active(state, "chat", True)
        paths = []
        for kind, n in (("bar", 4096), ("table", 4097)):
            shape = report(kind)
            answer = shape + " " * (n - len(shape.encode()))
            receipt = turn(state, chat.attach(state.user, target), answer)
            catalog = "tasks/" + receipt["root_id"] + "/results"
            (item,) = request(state.user, catalog)["items"]
            assert (
                item["kind"] == kind
                and item["verification"] == "unknown"
                and item["version"] == 1
            )
            assert item["size_bytes"] == n and item["inline"] == (
                answer if n <= 4096 else None
            )
            assert {f["name"] for f in item["files"]} >= {"记录.txt"}
            path = catalog + "/" + item["artifact_id"] + "/1"
            for suffix in ("/content", "/download"):
                assert state.user.get(path + suffix).raise_for_status().text == answer
            assert (
                state.user.get(
                    catalog + "/" + item["artifact_id"] + "/2/content"
                ).status_code
                == 404
            )
            samples = inspect_page(state, receipt, name, answer, item) if name else []
            paths.append((catalog, path))
            emit(
                "result",
                format=kind,
                bytes=n,
                inline=item["inline"] is not None,
                files=len(item["files"]),
                opened=len(samples),
                open_ms=samples,
                median_ms=median(samples) if samples else None,
            )
        request(
            state.user,
            "models/" + model["id"] + "/disable",
            {"version": model["version"]},
        )
        for catalog, path in paths:
            assert request(state.user, catalog)["items"] == []
            for suffix in ("/content", "/download"):
                assert state.user.get(path + suffix).status_code == 404
        assert len(state.model.book) == 2
        emit("denied", reads=4, history=0, additional_inference=0)
    emit("PASS")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
