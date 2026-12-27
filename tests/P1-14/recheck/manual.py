"""Serve the built P1-14 UI with two operator-chosen, ephemeral accounts."""

import argparse
import getpass
import os
import re
import secrets
import sys
from concurrent.futures import wait
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-13")]
from lab13 import lab

from app.identity import derive
from deploy.dev.first_run import background, validate_local_model


def prompt_password(role):
    password = getpass.getpass(f"设置本轮 {role} 密码（8 至 128 位字母和数字） ")
    if not re.fullmatch(r"(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9]{8,128}", password):
        raise SystemExit("请输入包含字母和数字的独立临时密码。")
    return password


@contextmanager
def session(mode, owner_password, member_password):
    if mode == "live":
        validate_local_model()
    with lab(mode, owner_password=owner_password) as (
        admin, db, pool, gateway, store, _, peer, api, accounts, _
    ):
        member = accounts["member"]["email"]
        salt = secrets.token_bytes(16)
        # Account credentials are immutable. Replace only the synthetic member before login.
        with admin.transaction():
            org, principal, workspace = admin.execute(
                "DELETE FROM local_account WHERE email=%s "
                "RETURNING org_id,principal_id,last_workspace_id",
                (member,),
            ).fetchone()
            admin.execute(
                "INSERT INTO local_account "
                "(org_id,principal_id,email,salt,password_hash,last_workspace_id) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (org, principal, member, salt, derive(member_password, salt), workspace),
            )
        if peer:
            peer.delay = 1.25
            peer.parts = ("西湖", "位于浙江省", "杭州市。")
            peer.text = "".join(peer.parts)
            peer.send_reasoning = True
        with background(pool, db, gateway, store) as job:
            yield api, {role: account["email"] for role, account in accounts.items()}, job


def smoke(api, accounts, passwords):
    origin = api.removesuffix("api/v1/")
    with httpx.Client(base_url=api, trust_env=False) as client:
        html = client.get(origin)
        assert html.status_code == 200 and re.search(r"/assets/[^\"]+\.js", html.text)
        assert client.get("auth/me").status_code == 401
        assert client.get("system/info").json()["setup_state"] == "ready"
    for role, email in accounts.items():
        with httpx.Client(base_url=api, trust_env=False) as client:
            login = client.post(
                "auth/login",
                json={"email": email, "password": passwords[role]},
                headers={"X-Requested-With": "aet-web"},
            )
            assert login.status_code == 200
            user = client.get("auth/me").json()
            assert user["email"] == email and user["is_owner"] == (role == "owner")
    print("PASS manual launcher served the bundle and both account roles", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("controlled", "live"))
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if not (Path(os.environ["AET_WEB_DIST"]) / "index.html").is_file():
        raise SystemExit("请先构建正式 Web 应用。")
    if not args.smoke and not sys.stdin.isatty():
        raise SystemExit("请从交互终端启动，以便隐藏密码输入。")
    passwords = {
        role: secrets.token_hex(20) + "A1" if args.smoke else prompt_password(role)
        for role in ("owner", "member")
    }
    if passwords["owner"] == passwords["member"]:
        raise SystemExit("请为两个隔离账号设置不同的临时密码。")
    with session(args.mode, passwords["owner"], passwords["member"]) as (
        api, accounts, job
    ):
        if args.smoke:
            smoke(api, accounts, passwords)
            return
        import msvcrt

        print(f"打开 {api.removesuffix('api/v1/')}  模型模式 {args.mode}", flush=True)
        print(f"所有者 {accounts['owner']}  普通成员 {accounts['member']}", flush=True)
        print("按回车结束并回收本轮隔离资源。", flush=True)
        while not job.done():
            if msvcrt.kbhit() and msvcrt.getwch() == "\r":
                break
            wait([job], timeout=0.25)


if __name__ == "__main__":
    main()
