"""Arguments of platform tools. Actor, scope and task identity come from the lease."""

import re
from typing import Annotated, Literal

from pydantic import Field, JsonValue, field_validator

from contracts.tasks import Id, Wire

Text = Annotated[str, Field(min_length=1, max_length=4096)]
Line = Annotated[int, Field(ge=1, le=1_000_000)]
Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]


class NoArgs(Wire):
    pass


class JobStart(Wire):
    arguments: dict[str, JsonValue]


class JobRead(Wire):
    job_id: str = Field(pattern=r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
    cursor: str | None = Field(default=None, max_length=4096)


class ChildRead(Wire):
    child_id: str = Field(pattern=r"^child_[0-9a-f]{48}$")
    cursor: str | None = Field(default=None, max_length=4096)


class Ask(Wire):
    question: Text

    @field_validator("question")
    @classmethod
    def usable(cls, value):
        if not value.strip():
            raise ValueError("empty question")
        return value


class Calculate(Wire):
    expression: str = Field(min_length=1, max_length=160, pattern=r"^[0-9+*/(). -]+$")


class Recall(Wire):
    key: Name


class MemorySearch(Wire):
    query: str = Field(max_length=256)
    after: Name | None = None
    limit: int = Field(default=5, ge=1, le=20)


class InstancePage(Wire):
    before: Id | None = None
    limit: int = Field(default=5, ge=1, le=20)


class Remember(Recall):
    value: Text
    expected_version: int = Field(ge=0, le=2_147_483_646)


class File(Wire):
    path: str = Field(min_length=1, max_length=256)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("path")
    @classmethod
    def relative(cls, value):
        if (
            not value.isprintable()
            or len(value.encode()) > 256
            or re.search(r"[:\\]", value)
            or any(part in ("", ".", "..") for part in value.split("/"))
        ):
            raise ValueError("relative path required")
        return value


class Read(File):
    start: Line = 1
    lines: int = Field(default=50, ge=1, le=200)


class Search(File):
    query: str = Field(min_length=1, max_length=256)


class Edit(File):
    line: Line
    before: str = Field(max_length=4096, pattern=r"^[^\r\n]*$")
    after: str = Field(max_length=4096, pattern=r"^[^\r\n]*$")


class Command(File):
    command: Literal["count_lines", "sha256", "sort"]
    timeout_ms: int = Field(default=500, ge=1, le=2000)


SPECS = {
    "start_job": (JobStart, "用已授权的持久连接启动作业，返回用于读取结果的本地句柄。"),
    "read_job": (JobRead, "读取当前任务启动的作业。若作业未完成，保存本次执行并等待。"),
    "start_job_child": (JobStart, "在隔离的子调用中启动持久作业，只返回子调用 ID。"),
    "read_job_child": (ChildRead, "让指定子调用读取自己的作业并把结果返回给当前任务。"),
    "yield_execution": (NoArgs, "保存当前步骤并释放执行资源，交由执行池续接。"),
    "ask_user": (Ask, "向当前任务的发起人提出一个问题，等待本人回答。"),
    "calculate": (Calculate, "计算带括号的十进制加减乘除。"),
    "current_date": (NoArgs, "查询服务器当前日期和时区。"),
    "inbox": (NoArgs, "列出当前任务中本人尚未回答的问题。"),
    "history": (NoArgs, "读取当前会话已交付的最近五条答复。"),
    "instance_history": (
        InstancePage,
        "按事件号倒序分页查看当前实例交付的问答，下一页使用 next 作为 before。",
    ),
    "search_memory": (
        MemorySearch,
        "检索当前角色的个人记忆，下一页使用 next 作为 after。",
    ),
    "recall": (Recall, "读取当前成员为本专家保存的记忆及版本。"),
    "remember": (Remember, "按版本保存当前成员给本专家的记忆，新建时使用版本零。"),
    "file_list": (NoArgs, "列出本次运行可用的文件及内容摘要。"),
    "file_read": (Read, "从指定行开始读取固定版本的文件。"),
    "file_search": (Search, "按字面文本检索固定版本，返回行号。"),
    "file_edit": (Edit, "核对版本和原行后替换指定行。"),
    "file_command": (Command, "对指定版本执行有限的行计数、摘要或排序操作。"),
}


PRESET_CHECK = "check_preset_edit"


def specification(name):
    if name == PRESET_CHECK:
        return NoArgs, "核验本人能否修改指定的预置提示词，不保存修改。"
    return SPECS[name]


def declaration(name):
    args, description = specification(name)
    schema = args.model_json_schema()
    for item in [schema, *schema["properties"].values()]:
        item.pop("title", None)
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": schema},
    }
