"""Export the deployed FastAPI application without enabling a documentation endpoint."""

import argparse
import json
import re
from copy import deepcopy
from pathlib import Path

from app.api import COOKIE, app

HERE = Path(__file__).resolve().parent
EXAMPLES = HERE.parents[1] / "examples"
CLIENTS = ("workflow.py", "workflow.mjs", "workflow.sh", "nginx.conf")


def contract(prefix):
    prefix = prefix.rstrip("/")
    if not re.fullmatch(r"(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*", prefix):
        raise ValueError("前缀须为本机路径，例如 /aet")
    spec = deepcopy(app.openapi())
    spec["servers"] = [{"url": prefix or "/"}]
    spec["info"]["title"] = "专家团队 API"
    components = spec["components"]
    components["securitySchemes"] = {
        "personalKey": {
            "type": "http",
            "scheme": "bearer",
            "description": "当前空间的个人 API 密钥",
        },
        "session": {"type": "apiKey", "in": "cookie", "name": COOKIE},
    }
    components["schemas"]["RequestError"] = {
        "type": "object",
        "required": ["error"],
        "properties": {
            "error": {
                "type": "object",
                "required": ["code", "message", "request_id"],
                "properties": {
                    field: {"type": "string"}
                    for field in ("code", "message", "request_id")
                },
            }
        },
    }
    for path, methods in spec["paths"].items():
        if not path.startswith("/api/v1/"):
            continue
        for method, operation in methods.items():
            if (
                method in ("post", "patch", "put", "delete")
                and "/job-callbacks/" not in path
            ):
                operation.setdefault("parameters", []).append(
                    {
                        "in": "header",
                        "name": "X-Requested-With",
                        "required": True,
                        "schema": {"type": "string", "const": "aet-web"},
                    }
                )
            if (
                path.startswith(
                    (
                        "/api/v1/tasks",
                        "/api/v1/conversations",
                        "/api/v1/chat/",
                        "/api/v1/jobs/",
                        "/api/v1/task-receipts",
                    )
                )
                or path == "/api/v1/auth/me"
            ):
                operation["security"] = [{"personalKey": []}, {"session": []}]
            elif path.startswith(
                ("/api/v1/auth/keys", "/api/v1/agents", "/api/v1/trials")
            ):
                operation["security"] = [{"session": []}]
            elif path == "/api/v1/operations":
                operation["security"] = [{"session": []}]
                operation["description"] = "仅公共空间的组织所有者或管理员可查看。"
            if method in ("post", "put", "delete") and (
                "/agent-connections/{cid}" in path
                or (
                    "/{agent_id}/" in path
                    and path.endswith(("/draft", "/preview", "/releases", "/restore"))
                )
            ):
                operation.setdefault("parameters", []).append(
                    {
                        "in": "header",
                        "name": "If-Match",
                        "required": True,
                        "schema": {"type": "string"},
                        "description": "当前草稿的 ETag",
                    }
                )
            responses = operation["responses"]
            if "422" in responses:
                responses["422"] = {
                    "description": "请求参数无效",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/RequestError"}
                        }
                    },
                }
            if path.endswith("/stream"):
                responses["200"] = {
                    "description": "SSE · task 事件带 id 和 previous，reset 后重新核对权限和快照",
                    "content": {"text/event-stream": {"schema": {"type": "string"}}},
                }
            elif path.endswith(
                (
                    "/results/{artifact_id}/{version}/content",
                    "/results/{artifact_id}/{version}/download",
                )
            ):
                responses["200"]["content"] = {
                    "text/plain": {"schema": {"type": "string"}}
                }
            elif path.endswith("/agent-connections/{cid}/trial"):
                responses["200"] = {
                    "description": "只读工具单次试跑，直接返回结果",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["result"],
                                "properties": {"result": {}},
                            }
                        }
                    },
                }
            elif path == "/api/v1/tasks" and method == "post":
                responses["200"]["description"] = (
                    "异步受理收据。包括 mode=once，完成后再查快照。"
                )
    return spec


def export(out, prefix):
    spec = contract(prefix)
    files = {name: (EXAMPLES / name).read_text("utf-8") for name in CLIENTS}
    embedded = json.dumps({"spec": spec, "files": files}, ensure_ascii=False).replace(
        "<", "\\u003c"
    )
    page = (HERE / "page.html").read_text("utf-8").replace("{{bundle}}", embedded)
    out.mkdir(parents=True, exist_ok=True)
    (out / "openapi.json").write_text(
        json.dumps(spec, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (out / "index.html").write_text(page, encoding="utf-8", newline="\n")
    print(f"{len(spec['paths'])} paths · {out.resolve().as_uri()}/index.html")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--prefix", default="", help="reverse proxy path, e.g. /aet")
    args = parser.parse_args()
    export(args.out, args.prefix)
