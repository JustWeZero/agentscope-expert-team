"""Preview and install standalone skills into the authenticated workspace."""

from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import AfterValidator, Field
from starlette.concurrency import run_in_threadpool

from app.identity import Rejected
from app.skills import imports
from app.skills.packages import Load, Manifest, RepositorySource
from app.tools import capabilities
from contracts.tasks import Wire
from contracts.tools.mcp import Fingerprint

RepositoryName = Annotated[str, Field(max_length=180), AfterValidator(imports.repository_name)]
SkillPath = Annotated[str, Field(min_length=1, max_length=1024)]


class Repository(Wire):
    repository: RepositoryName
    ref: str | None = Field(default=None, max_length=255)


class Archive(Wire):
    content: str = Field(max_length=(imports.ZIP_BYTES + 2) // 3 * 4, repr=False)


class GitHubFile(Wire):
    repository: RepositoryName
    commit: str = Field(pattern=imports.COMMIT)
    path: SkillPath


class Selection(Wire):
    fingerprint: Fingerprint
    load: Load = "lazy"


class InstallArchive(Archive, Selection):
    path: SkillPath


class InstallGitHub(GitHubFile, Selection):
    pass


async def _documents(body: Archive | GitHubFile) -> list[imports.Document]:
    if isinstance(body, Archive):
        return await run_in_threadpool(imports.archive_documents, body.content)
    return [await imports.repository_document(body.repository, body.commit, body.path)]


def routes(account) -> APIRouter:
    router = APIRouter(prefix="/skills")

    @router.post("/repository")
    async def repository(body: Repository, request: Request):
        with account(request):
            pass
        return await imports.repository_tree(body.repository, body.ref)

    @router.post("/preview")
    async def preview(body: Archive | GitHubFile, request: Request):
        with account(request):
            pass
        return {"skills": [doc.preview() for doc in await _documents(body)]}

    @router.post("/install", status_code=201)
    async def install(body: InstallArchive | InstallGitHub, request: Request):
        with account(request):
            pass
        documents = await _documents(body)
        selected = next((doc for doc in documents if doc.path == body.path), None)
        if not selected or selected.fingerprint != body.fingerprint:
            raise Rejected(409, "source_changed", "技能已变化，请重新预览。")
        skill = selected.skill.model_copy(update={"load": body.load})
        source = "zip" if isinstance(body, InstallArchive) else RepositorySource(
            repository=body.repository, commit=body.commit, path=body.path,
        )
        manifest = Manifest(name=skill.name, skills=(skill,), skill_source=source)
        with account(request) as (db, scope):
            item = capabilities.install(db, scope, manifest)
            return capabilities.publish(db, scope, int(item["package_id"]), item["revision"])

    return router
