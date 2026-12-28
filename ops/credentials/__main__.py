"""Manage a single deployment's MCP credentials without putting secrets in argv."""

import argparse
import asyncio
import getpass
import os
import sys
import warnings

import psycopg

from app.connectors.security import rotate, store, verify
from app.storage import Scope, scoped


def arguments():
    parser = argparse.ArgumentParser(description="核验目标库并管理 MCP 凭据。")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("inspect", help="只读显示目标库标识")
    for action, title in (("create", "保存新凭据"), ("verify", "只读核实原端点与主体"), ("rotate", "重检后轮换")):
        item = commands.add_parser(action, help=title)
        item.add_argument("--database", required=True, help="独立核对过的目标库标识")
        item.add_argument("--scope", type=int, required=True, help="操作者的成员范围编号")
        item.add_argument("--shared", action="store_true", help="管理空间凭据")
        item.add_argument("--endpoint", required=True)
        if action != "create":
            item.add_argument("--credential", type=int, required=True)
            item.add_argument("--version", type=int, required=True)
            item.add_argument("--subject", required=True, help="原检测确认的远端主体")
        if action == "verify":
            item.add_argument("--fingerprint", required=True, help="原检测确认的端点指纹")
        else:
            item.add_argument("--stdin", action="store_true", help="仅从非终端管道接收一行凭据")
    return parser.parse_args()


def read_token(pipe):
    if pipe:
        if sys.stdin.isatty():
            raise ValueError
        return sys.stdin.readline(4098).rstrip("\r\n")
    if not sys.stdin.isatty():
        raise ValueError
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass("MCP 凭据（不回显） ")


def execute(db, args):
    db.execute("SET search_path = pg_catalog, public, pg_temp")
    system, name, oid, org = db.execute(
        """SELECT system_identifier,datname,oid,org_id
           FROM pg_control_system(),pg_database,organization
           WHERE datname=current_database() AND to_regclass('public.mcp_credential') IS NOT NULL"""
    ).fetchone()
    identity = f"{system}/{name}/{oid}/{org}"
    if args.action == "inspect":
        print(identity)
        return 0
    if identity != args.database:
        print("目标库不匹配，未读取或更改凭据。", file=sys.stderr)
        return 2
    scope = Scope(*db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id FROM membership
           WHERE scope_id=%s AND org_id=%s AND enabled""", (args.scope, org),
    ).fetchone())
    if args.action == "create":
        secret = read_token(args.stdin)
        with scoped(db, scope):
            credential = store(db, scope, args.endpoint, secret, shared=args.shared)
        print(f"已创建凭据 {credential}，版本 1。发布前请检测。")
        return 0
    values = (db, scope, args.endpoint, args.credential, args.version)
    if args.action == "verify":
        result = asyncio.run(verify(
            *values, fingerprint=args.fingerprint, subject=args.subject, shared=args.shared,
        ))
        print(f"原端点匹配={result.same_endpoint}，原主体匹配={result.same_subject}。")
        return 0 if result.same_endpoint and result.same_subject else 2
    version = asyncio.run(rotate(
        *values, read_token(args.stdin), subject=args.subject, shared=args.shared,
    ))
    print(f"已轮换凭据 {args.credential}，版本 {version}。请重新绑定并检测。")
    return 0


def main():
    args = arguments()
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5) as db:
            return execute(db, args)
    except Exception:
        print("管理操作失败。请核对目标库、权限、证书、凭据和原主体。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
