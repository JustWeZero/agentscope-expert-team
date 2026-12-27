from typing import Annotated

from fastapi import APIRouter, Path, Request, Response

from app import results
from contracts.tasks import Id

Version = Annotated[int, Path(ge=1, le=2**31 - 1)]


def routes(task_session):
    router = APIRouter(prefix="/api/v1/tasks/{root_id}/results")

    @router.get("")
    def catalog(root_id: Id, request: Request):
        with task_session(request) as (db, sid):
            return results.read(db, sid, int(root_id))

    def payload(request, root_id, artifact_id, version, download):
        with task_session(request) as (db, sid):
            _, text = results.read(db, sid, int(root_id), int(artifact_id), version)
        headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if download:
            headers["Content-Disposition"] = (
                f'attachment; filename="result-{artifact_id}-v{version}.txt"'
            )
        return Response(text, media_type="text/plain", headers=headers)

    @router.get("/{artifact_id}/{version}/content")
    def content(root_id: Id, artifact_id: Id, version: Version, request: Request):
        return payload(request, root_id, artifact_id, version, False)

    @router.get("/{artifact_id}/{version}/download")
    def download(root_id: Id, artifact_id: Id, version: Version, request: Request):
        return payload(request, root_id, artifact_id, version, True)

    return router
