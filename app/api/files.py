"""Scope-bound file history and immutable version downloads."""

from contextlib import contextmanager
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Path, Query, Request, Response
from fastapi.responses import JSONResponse

from app import files
from app.identity import Rejected
from app.storage import scoped
from contracts.tasks import Id

Edition = Annotated[int, Path(ge=1, le=2**31 - 1)]
LIMIT = 64 * 1024


def routes(connect, current_identity):
    router = APIRouter(prefix="/api/v1/files")

    @contextmanager
    def session(request, *allowed, expected=None):
        params = request.query_params
        if set(params).difference(allowed) or len(params.multi_items()) != len(params):
            raise Rejected(422, "invalid_input", "请检查查询参数。")
        with connect() as auth:
            scope = current_identity(auth, request).scope
        if expected is not None and expected != scope:
            raise Rejected(403, "forbidden", "当前身份或空间已变化，请重新打开。")
        try:
            with connect("TASK_DATABASE_URL") as db, scoped(db, scope):
                yield db, scope
        except PermissionError as exc:
            raise Rejected(403, "forbidden", "当前空间已不可用。") from exc

    @router.get("")
    def catalog(request: Request, root_id: Id | None = None):
        with session(request, "root_id") as (db, scope):
            return {
                "items": files.catalog(
                    db, scope.scope_id, int(root_id) if root_id else None
                )
            }

    @router.get("/{root_id}/{file_id}")
    def history(request: Request, root_id: Id, file_id: Id):
        with session(request) as (db, scope):
            return files.history(db, (scope.scope_id, int(root_id), int(file_id)))

    def fetch(request, root_id, file_id, version, *, preview):
        with session(request) as (db, scope):
            key = (scope.scope_id, int(root_id), int(file_id))
            name, mime, content = files.version(db, key, version)
            if preview and mime not in files.TEXT:
                raise Rejected(415, "invalid_mime", "此版本仅支持下载原文件。")
        data = files.read(content)
        with session(request, expected=scope) as (db, _):
            if files.version(db, key, version) != (name, mime, content):
                raise files.missing()
        headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if preview:
            headers["X-Truncated"] = "true" if len(data) > LIMIT else "false"
            return Response(
                data[:LIMIT].decode("utf8", errors="ignore"),
                media_type="text/plain",
                headers=headers,
            )
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(
            name, safe=""
        )
        return Response(data, media_type=mime, headers=headers)

    @router.get("/{root_id}/{file_id}/{version}/preview")
    def preview(request: Request, root_id: Id, file_id: Id, version: Edition):
        return fetch(request, root_id, file_id, version, preview=True)

    @router.get("/{root_id}/{file_id}/{version}/download")
    def download(request: Request, root_id: Id, file_id: Id, version: Edition):
        return fetch(request, root_id, file_id, version, preview=False)

    @router.post("/{root_id}", status_code=201)
    def create(request: Request, root_id: Id, body: files.Create):
        with session(request) as (db, scope):
            files.root(db, scope.scope_id, int(root_id))
        with (
            files.staged(body.text) as data,
            session(request, expected=scope) as (db, _),
        ):
            return files.create(db, scope.scope_id, int(root_id), body, data)

    @router.post("/{root_id}/{file_id}")
    def publish(request: Request, root_id: Id, file_id: Id, body: files.Change):
        with session(request) as (db, scope):
            key = (scope.scope_id, int(root_id), int(file_id))
            files.version(db, key, body.expected_version)
        with (
            files.staged(body.text) as data,
            session(request, expected=scope) as (db, _),
        ):
            result = files.publish(db, key, body, data)
        if result["status"] == "conflict":
            error = {
                "code": "file_conflict",
                "message": "文件已更新。本次修改已保存为冲突版本，请核对最新内容后补交。",
                "request_id": request.state.request_id,
                **result,
            }
            return JSONResponse({**error, "error": error}, status_code=409)
        return result

    @router.delete("/{root_id}/{file_id}", status_code=204)
    def remove(
        request: Request,
        root_id: Id,
        file_id: Id,
        expected_version: Annotated[int, Query(ge=1, le=2**31 - 1)],
    ):
        with session(request, "expected_version") as (db, scope):
            files.delete(
                db, (scope.scope_id, int(root_id), int(file_id)), expected_version
            )
        return Response(status_code=204)

    return router
