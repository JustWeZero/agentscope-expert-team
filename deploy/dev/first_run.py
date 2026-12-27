"""Launch the shipped UI and services on fresh loopback ports for one local session."""

import argparse
import getpass
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-13")]
from lab13 import emit, lab

from app.runner import serve


@contextmanager
def background(pool, db, gateway, store):
    stop = Event()
    ready = Event()

    def drive():
        with pool:
            ready.set()
            serve(pool, db, gateway, store, stop, lambda **r: emit("execution", **r))

    def stopped(job):
        if job.exception() is not None:
            print(
                "执行服务异常停止，已关闭执行槽。请结束实验并检查服务。",
                file=sys.stderr,
            )
        ready.set()

    with ThreadPoolExecutor(1) as threads:
        job = threads.submit(drive)
        job.add_done_callback(stopped)
        try:
            ready.wait()
            if job.done():
                job.result()
            yield job
        finally:
            stop.set()
            wait([job], timeout=125)
        job.result()


def validate_local_model():
    port = int(os.environ["AET_TEST_VLLM_PORT"])
    key = Path(os.environ["AET_TEST_VLLM_KEY_FILE"]).read_text("ascii").strip()
    if not 1024 <= port <= 65535 or not re.fullmatch(r"[!-~]{12,4096}", key):
        raise SystemExit("本机连接配置无效。")
    with httpx.Client(
        base_url=f"http://127.0.0.1:{port}", trust_env=False, follow_redirects=False
    ) as client:
        if client.get("/v1/models").status_code != 401:
            raise SystemExit("未确认本机 vLLM 强制鉴权。")
        data = (
            client.get("/v1/models", headers={"Authorization": "Bearer " + key})
            .raise_for_status()
            .json()
        )
        if not any(
            m["id"] == "Qwen3.5-9B" and m.get("max_model_len") == 2048
            for m in data["data"]
        ):
            raise SystemExit("当前服务未提供窗口为 2,048 Token 的 Qwen3.5-9B。")


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    if not (Path(os.environ["AET_WEB_DIST"]) / "index.html").is_file():
        raise SystemExit("请先构建正式 Web 应用。")
    validate_local_model()
    password = getpass.getpass("为本次隔离实验设置登录密码（8 至 128 位字母和数字） ")
    if not re.fullmatch(r"(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9]{8,128}", password):
        raise SystemExit("请同时使用字母和数字。")
    with lab("live", owner_password=password) as (
        _,
        db,
        pool,
        gateway,
        store,
        _,
        _,
        api,
        accounts,
        _,
    ):
        email = accounts["owner"]["email"]
        with background(pool, db, gateway, store) as job:
            import msvcrt

            print("浏览器打开", api.split("api/v1")[0], "登录账号", email, flush=True)
            print("按回车结束实验并清理本次数据库、对象存储与执行槽。", flush=True)
            while not job.done():
                if msvcrt.kbhit() and msvcrt.getwch() == "\r":
                    break
                wait([job], timeout=0.25)


if __name__ == "__main__":
    main()
