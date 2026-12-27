"""Account preferences and reusable prompts. A null owner denotes an organization preset."""

from collections.abc import Callable
from typing import Annotated, Literal

from psycopg import Connection, errors
from pydantic import AfterValidator, Field

from app import identity
from app.access import Channel, Personal, Preset, allowed, audit
from app.identity import Identity, Rejected
from app.storage import Scope
from contracts.tasks import Wire, nonblank


class Preferences(Wire):
    send_mode: Literal["enter", "ctrl_enter"]


class Prompt(Wire):
    name: Annotated[str, Field(max_length=60), AfterValidator(nonblank)]
    body: Annotated[str, Field(max_length=8000), AfterValidator(nonblank)]


class CreatePrompt(Prompt):
    scope: Literal["personal", "preset"]


def bind(db: Connection, user: Identity) -> None:
    db.execute(
        """SELECT set_config('app.org_id',%s,true),set_config('app.principal_id',%s,true)""",
        (str(user.scope.org_id), str(user.scope.principal_id)),
    )


def prompt_row(row):
    key, owner, name, body, _ = row
    return dict(
        prompt_id=str(key),
        scope="personal" if owner else "preset",
        name=name,
        body=body,
    )


def read(db: Connection, user: Identity) -> dict:
    bind(db, user)
    row = db.execute("SELECT send_mode FROM account_preference").fetchone()
    prompts = db.execute(
        """SELECT prompt_id,owner_id,name,body,version FROM prompt_template
           ORDER BY owner_id NULLS LAST,name,prompt_id"""
    ).fetchall()
    return dict(
        send_mode=row[0] if row else "enter",
        manage_presets=allowed(user, "edit", Preset(user.scope.org_id, True)),
        prompts=[prompt_row(item) for item in prompts],
    )


def write(
    db: Connection,
    authenticate: Callable[[], Identity],
    body: Preferences | Prompt | None,
    prompt_id: int | None = None,
    *,
    channel: Channel = "api",
) -> dict | None:
    with db.transaction():
        user = authenticate()
        bind(db, user)
        org, person = user.scope.org_id, user.scope.principal_id
        if isinstance(body, Preferences):
            db.execute(
                """INSERT INTO account_preference(org_id,principal_id,send_mode) VALUES (%s,%s,%s)
                   ON CONFLICT (org_id,principal_id) DO UPDATE SET send_mode=excluded.send_mode""",
                (org, person, body.send_mode),
            )
            audit(db, user, channel, "preferences.update", True)
            return body.model_dump()

        if isinstance(body, CreatePrompt):
            operation = "prompt.create"
            owner = person if body.scope == "personal" else None
        else:
            operation = "prompt.delete" if body is None else "prompt.update"
            target = db.execute(
                "SELECT owner_id FROM prompt_template WHERE prompt_id=%s", (prompt_id,)
            ).fetchone()
            if not target:
                raise Rejected(404, "not_found", "找不到提示词，请刷新列表。")
            owner = target[0]
        resource = (
            Preset(org, True) if owner is None else Personal(org, owner, "prompt")
        )
        if allowed(user, "delete" if body is None else "edit", resource):
            try:
                row = mutate(db, org, owner, body, prompt_id)
            except errors.UniqueViolation:
                raise Rejected(
                    409, "duplicate_prompt", "此范围已有同名提示词，请更换名称。"
                ) from None
            if not row:
                raise Rejected(404, "not_found", "找不到提示词，请刷新列表。")
            audit(db, user, channel, operation, True, row[0], row[4])
            return prompt_row(row) if body else None
        audit(db, user, channel, operation, False, prompt_id)
    raise Rejected(
        403,
        "preset_forbidden",
        "仅组织管理员可管理预置提示词。请刷新权限或保存为个人提示词。",
    )


def mutate(db, org, owner, body, prompt_id):
    if isinstance(body, CreatePrompt):
        statement = "INSERT INTO prompt_template(org_id,owner_id,name,body) VALUES (%s,%s,%s,%s)"
        args = (org, owner, body.name.strip(), body.body)
    elif body is None:
        statement = "DELETE FROM prompt_template WHERE prompt_id=%s"
        args = (prompt_id,)
    else:
        statement = "UPDATE prompt_template SET name=%s,body=%s,version=version+1 WHERE prompt_id=%s"
        args = (body.name.strip(), body.body, prompt_id)
    return db.execute(
        statement + " RETURNING prompt_id,owner_id,name,body,version", args
    ).fetchone()


def tool_write(
    db: Connection,
    scope: Scope,
    body: Preferences | Prompt | None,
    prompt_id: int | None = None,
) -> dict | None:
    def resolve():
        actor = identity.resolve(
            db, scope.org_id, scope.principal_id, scope.workspace_id, explicit=True
        )
        if actor.scope != scope:
            raise Rejected(403, "forbidden", "当前成员权限已变化。")
        return actor

    return write(db, resolve, body, prompt_id, channel="tool")
