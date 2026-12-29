"""Offline workspace upgrade. Each output line describes a committed transaction."""

import argparse
import json
import os
import sys
from hashlib import sha256

import psycopg

from app.storage.migrate import MIGRATIONS
from ops.production.snapshot import table_digest

HISTORY = [
    "workspace",
    "membership",
    "resource",
    "resource_version",
    "model_binding",
    "model_release",
    "agent_binding",
    "agent_draft",
    "agent_draft_revision",
    "agent_publication",
    "preset_policy",
    "preset_receiver",
    "preset_restriction",
    "space_resource",
    "space_reference",
    "space_release",
    "space_agent",
    "space_agent_revision",
    "space_agent_publication",
    "space_agent_reference",
    "conversation",
    "chat_instance",
    "task_instance",
    "root_task",
    "revision",
    "task",
    "attempt",
    "receipt",
    "agent_trial",
    "agent_trial_receipt",
    "supervisor_plan",
    "supervisor_decision",
    "supervisor_receipt",
    "event",
    "outbox",
    "step",
    "checkpoint",
    "stored_object",
    "object_ref",
    "model_call",
    "expert_output",
    "tool_call",
    "task_message",
    "question",
    "execution_wait",
    "execution_wait_item",
    "execution_child",
    "intent",
    "operation",
    "verification",
    "external_job",
]


class Refused(Exception):
    pass


def inventory(db):
    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    db.execute("SET LOCAL TIME ZONE 'UTC'")
    tables = {
        name
        for (name,) in db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        )
    }
    result = {
        "schema": None,
        "tables": {name: table_digest(db, name) for name in HISTORY if name in tables},
        "missing": sorted(set(HISTORY) - tables),
    }
    if "schema_migrations" in tables:
        result["schema"] = db.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0]
    if "workspace" in tables:
        result["workspaces"] = db.execute(
            "SELECT workspace_id,kind FROM workspace ORDER BY workspace_id"
        ).fetchall()
    if "space_agent_default" in tables:
        result["defaults"] = db.execute(
            "SELECT workspace_id,agent_id,version FROM space_agent_default ORDER BY workspace_id"
        ).fetchall()
    if "workspace_upgrade" in tables:
        result["applied"] = db.execute(
            "SELECT workspace_id,change_id FROM workspace_upgrade WHERE rolled_back_at IS NULL ORDER BY 1"
        ).fetchall()
    if "operation" in tables:
        result["unresolved"] = db.execute("""
            SELECT count(*) FROM operation WHERE tracking='active' AND receipt_ref IS NULL
        """).fetchone()[0]
    if "execution_wait" in tables:
        result["waiting"] = db.execute(
            "SELECT count(*) FROM execution_wait WHERE resumed_epoch IS NULL"
        ).fetchone()[0]
    return result


def preflight(db):
    db.execute("SET LOCAL lock_timeout='5s'")
    if not db.execute("SELECT to_regclass('public.workspace_upgrade')").fetchone()[0]:
        raise Refused("schema_upgrade_required")
    expected = [
        (i, path.name, sha256(path.read_text(encoding="utf8").encode()).hexdigest())
        for i, path in enumerate(sorted(MIGRATIONS.glob("*.sql")), 1)
    ]
    if (
        db.execute(
            "SELECT version,filename,sha256 FROM schema_migrations ORDER BY 1"
        ).fetchall()
        != expected
    ):
        raise Refused("schema_mismatch")
    if db.execute("SELECT to_regclass('public.deployment_admission')").fetchone()[0]:
        closed = db.execute(
            "SELECT NOT accepting FROM deployment_admission WHERE singleton FOR SHARE"
        ).fetchone()
        if closed != (True,):
            raise Refused("drain_required")
    elif os.getenv("TASK_ADMISSION_OPEN") != "0":
        raise Refused("drain_required")


def compatible(db, workspace):
    return db.execute(
        """
        SELECT NOT EXISTS (
            SELECT FROM execution_wait w JOIN membership m USING(scope_id)
            WHERE m.workspace_id=%s AND w.resumed_epoch IS NULL AND NOT EXISTS (
                SELECT FROM queue_policy p JOIN executor x USING(isolation)
                WHERE (p.org_id,p.workspace_id)=(m.org_id,m.workspace_id)
                  AND executor_compatible(x,p) AND x.agent_ready AND x.expires_at>clock_timestamp()
            )
        )
    """,
        (workspace,),
    ).fetchone()[0]


def change(db, workspace, action, requested):
    preflight(db)
    row = db.execute(
        "SELECT org_id FROM workspace WHERE workspace_id=%s AND archived_at IS NULL FOR UPDATE",
        (workspace,),
    ).fetchone()
    if not row:
        raise Refused("workspace_unavailable")
    key = (row[0], workspace)
    if not compatible(db, workspace):
        raise Refused("compatible_worker_required")
    current = db.execute(
        """
        SELECT agent_id,version FROM space_agent_default
        WHERE (org_id,workspace_id)=(%s,%s) FOR UPDATE
    """,
        key,
    ).fetchone() or (None, None)
    saved = db.execute(
        """
        SELECT change_id,previous_agent,previous_version,agent_id,version FROM workspace_upgrade
        WHERE (org_id,workspace_id)=(%s,%s) AND rolled_back_at IS NULL
    """,
        key,
    ).fetchone()
    if saved and saved[3:] != current:
        raise Refused("default_changed")
    if action == "rollback":
        if not saved:
            return {"status": "unchanged"}
        target = saved[1:3]
    else:
        target = requested or current
        if saved and target != current:
            raise Refused("already_applied")
    model = None
    if target[0] is not None:
        model = db.execute(
            """
            SELECT p.model_id,p.model_version FROM space_agent_publication p
            JOIN space_agent_state s USING(org_id,workspace_id,agent_id,version)
            JOIN space_release r ON (r.org_id,r.workspace_id,r.id,r.version)=
                (p.org_id,p.workspace_id,p.model_id,p.model_version)
            WHERE (p.org_id,p.workspace_id,p.agent_id,p.version)=(%s,%s,%s,%s)
              AND s.available AND s.kind='supervisor' FOR SHARE OF p,r
        """,
            key + target,
        ).fetchone()
        if not model:
            raise Refused("supervisor_or_model_unavailable")
    if target != current:
        if target[0] is None:
            db.execute(
                "DELETE FROM space_agent_default WHERE (org_id,workspace_id)=(%s,%s)",
                key,
            )
        elif current[0] is None:
            db.execute(
                "INSERT INTO space_agent_default VALUES (%s,%s,%s,%s)", key + target
            )
        else:
            db.execute(
                """
                UPDATE space_agent_default SET agent_id=%s,version=%s
                WHERE (org_id,workspace_id)=(%s,%s)
            """,
                target + key,
            )
    if action == "rollback":
        db.execute(
            """
            UPDATE workspace_upgrade SET rolled_back_at=clock_timestamp(),rolled_back_by=session_user
            WHERE change_id=%s
        """,
            (saved[0],),
        )
        status, change_id = "rolled_back", saved[0]
    elif saved:
        status, change_id = "unchanged", saved[0]
    else:
        (change_id,) = db.execute(
            """
            INSERT INTO workspace_upgrade(org_id,workspace_id,previous_agent,previous_version,agent_id,version)
            VALUES (%s,%s,%s,%s,%s,%s) RETURNING change_id
        """,
            key + current + target,
        ).fetchone()
        status = "applied"
    return {
        "status": status,
        "change_id": change_id,
        "supervisor": target if target[0] else None,
        "model": model,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("inventory", help="read-only history and pending counts")
    apply = commands.add_parser(
        "apply", help="retain current defaults unless explicitly selected"
    )
    rollback = commands.add_parser("rollback", help="restore the previous defaults")
    for command in (apply, rollback):
        command.add_argument("--workspace", type=int, required=True, action="append")
    apply.add_argument("--supervisor", type=int)
    apply.add_argument("--version", type=int)
    args = parser.parse_args()
    requested = None
    if args.action == "apply" and (
        args.supervisor is not None or args.version is not None
    ):
        if not args.supervisor or not args.version or len(args.workspace) != 1:
            parser.error("provide --supervisor and --version for one workspace")
        requested = (args.supervisor, args.version)
    workspace = None
    try:
        url = os.getenv("DATABASE_URL")
        if not url:
            from deploy.compose.service import dsn

            url = dsn("postgres")
        with psycopg.connect(url, autocommit=True) as db:
            if args.action == "inventory":
                with db.transaction():
                    result = inventory(db)
                print(json.dumps(result))
                return 0
            for workspace in args.workspace:
                with db.transaction():
                    result = change(db, workspace, args.action, requested)
                print(json.dumps({"workspace": workspace, **result}), flush=True)
        return 0
    except (Refused, psycopg.Error, OSError, ValueError, ImportError) as exc:
        reason = (
            str(exc)
            if isinstance(exc, Refused)
            else getattr(exc, "sqlstate", None) or type(exc).__name__
        )
        print(json.dumps({"workspace": workspace, "error": reason}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
