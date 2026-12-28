"""Preview and install standalone skills into the authenticated workspace."""

from typing import Annotated

from fastapi import APIRouter, Request, Response
from pydantic import AfterValidator, Field
from starlette.concurrency import run_in_threadpool

from app.identity import Rejected
from app.skills import imports
from app.skills.archives import MAX_SKILLS
from app.skills.packages import Load, Manifest, RepositorySource
from app.tools import capabilities
from contracts.tasks import Id, Wire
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


class Pick(Selection):
    path: SkillPath


class InstallArchive(Archive, Pick):
    pass


class Batch(Archive):
    selections: list[Pick] = Field(min_length=1, max_length=MAX_SKILLS)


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
    async def install(body: InstallArchive | InstallGitHub | Batch, request: Request):
        with account(request):
            pass
        documents = {doc.path: doc for doc in await _documents(body)}
        selections = body.selections if isinstance(body, Batch) else [body]
        source = "zip" if isinstance(body, Archive) else RepositorySource(
            repository=body.repository, commit=body.commit, path=body.path,
        )
        pending = {}
        for pick in selections:
            doc = documents.get(pick.path)
            if not doc or doc.fingerprint != pick.fingerprint:
                raise Rejected(409, "source_changed", "技能或附件已变化，请重新预览。")
            skill = doc.skill.model_copy(update={"load": pick.load})
            if skill.name in pending:
                raise Rejected(409, "duplicate_package", f"同名 Skill {skill.name} 只能选择一项。")
            manifest = Manifest(name=skill.name, skills=(skill,), skill_source=source)
            pending[skill.name] = (manifest, doc.directory)
        installed = []
        with account(request) as (db, scope):
            for name in sorted(pending):
                manifest, directory = pending[name]
                item = capabilities.install(db, scope, manifest, directory.content if directory else None)
                installed.append(capabilities.publish(db, scope, int(item["package_id"]), item["revision"]))
        return {"packages": installed} if isinstance(body, Batch) else installed[0]

    @router.get("/{package_id}/archive")
    def download(package_id: Id, digest: Fingerprint, request: Request):
        with account(request) as (db, scope):
            try:
                content = capabilities.archive(db, scope, int(package_id), digest)
            except capabilities.CapabilityDenied:
                raise Rejected(404, "not_found", "当前空间找不到此 Skill 或版本已停用。") from None
        return Response(content, media_type="application/zip", headers={
            "Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="skill-{package_id}.zip"',
            "X-Content-Type-Options": "nosniff",
        })

    return router
