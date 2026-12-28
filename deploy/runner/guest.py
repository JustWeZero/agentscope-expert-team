"""PID 1 in a disposable Linux sandbox, started via python -I -u -c."""

import base64
import errno
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

CGROUP = Path("/sys/fs/cgroup")
LIMITS = {"cpu.max": "50000 100000", "memory.max": "100663296", "pids.max": "32"}
MAX_FILE = 256 * 1024
MAX_LINE = 352 * 1024


def require(condition):
    if not condition:
        raise ValueError


def usage():
    cpu = dict(line.split() for line in (CGROUP / "cpu.stat").read_text().splitlines())
    return {
        "memory_peak_B": int((CGROUP / "memory.peak").read_text()),
        "cpu_us": int(cpu["usage_usec"]),
        "pids": int((CGROUP / "pids.current").read_text()),
    }


def check_storage():
    report = {"mounts": []}
    for path in ("/root-write", "/etc/write"):
        try:
            with open(path, "xb"):
                raise ValueError
        except OSError as exc:
            require(exc.errno == errno.EROFS)
            report[path] = exc.errno

    sizes = {"/work": 4 * 1024**2, "/tmp": 2 * 1024**2}
    for line in Path("/proc/mounts").read_text().splitlines():
        _, path, kind, options, *_ = line.split()
        if path not in sizes:
            require(
                path in ("/", "/etc/hosts", "/etc/hostname", "/etc/resolv.conf")
                or path.split("/")[1] in ("proc", "sys", "dev")
            )
            continue
        require(kind == "tmpfs")
        require({"rw", "noexec", "nodev", "nosuid"} <= set(options.split(",")))
        info = os.stat(path)
        require(
            info.st_uid == info.st_gid == 65532 and stat.S_IMODE(info.st_mode) == 0o700
        )
        fs = os.statvfs(path)
        require(fs.f_blocks * fs.f_frsize == sizes.pop(path))
        report["mounts"].append(line)
        probe = Path(path, ".noexec")
        with probe.open("xb") as output:
            output.write(b"#!/bin/sh\nexit 0\n")
        probe.chmod(0o700)
        try:
            subprocess.run([probe], check=True, timeout=1)
            raise ValueError
        except OSError as exc:
            require(exc.errno == errno.EACCES)
            report["noexec"] = exc.errno
        finally:
            probe.unlink()
    require(not sizes)
    return report


def ready(arch):
    require(os.getpid() == 1 and sys.platform == "linux")
    machine = os.uname().machine
    require(machine == {"amd64": "x86_64", "arm64": "aarch64"}[arch])
    require(os.getuid() == os.geteuid() == os.getgid() == os.getegid() == 65532)
    require(set(os.getgroups()) <= {65532})
    status = dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
    )
    for cap in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
        require(int(status[cap], 16) == 0)
    require(int(status["NoNewPrivs"]) == 1 and int(status["Seccomp"]) == 2)
    limits = {key: (CGROUP / key).read_text().strip() for key in LIMITS}
    require(limits == LIMITS and int((CGROUP / "memory.swap.max").read_text()) == 0)
    require(os.getcwd() == "/work" and not os.listdir(".") and not os.listdir("/tmp"))
    require(os.listdir("/sys/class/net") == ["lo"])
    require(not os.path.lexists("/var/run/docker.sock"))
    require(
        os.environ.keys()
        <= {
            "PATH",
            "HOME",
            "HOSTNAME",
            "LANG",
            "GPG_KEY",
            "PYTHON_VERSION",
            "PYTHON_SHA256",
            "AET_INSTANCE",
        }
    )
    require(len(os.environ.get("AET_INSTANCE", "").encode()) <= 256)
    return {
        "machine": machine,
        "python": sys.version.split()[0],
        "uid": os.getuid(),
        "gid": os.getgid(),
        "caps": int(status["CapEff"], 16),
        "nnp": int(status["NoNewPrivs"]),
        "seccomp": int(status["Seccomp"]),
        "cwd": os.getcwd(),
        "files": os.listdir("."),
        "tmp": os.listdir("/tmp"),
        "interfaces": os.listdir("/sys/class/net"),
        "socket": False,
        "env": sorted(os.environ),
        "namespaces": {
            key: os.readlink("/proc/self/ns/" + key)
            for key in ("pid", "mnt", "net", "ipc")
        },
        "limits": limits,
        "load": Path("/proc/loadavg").read_text().strip(),
        **check_storage(),
        **usage(),
    }


@contextmanager
def work_file(path, create=False, *, edit=False):
    require(len(path.encode()) <= 256 and path.isprintable())
    require("\\" not in path and ":" not in path)
    parts = path.split("/")
    require(len(parts) <= 16 and not {"", ".", ".."}.intersection(parts))
    directory = os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(".", directory)
    try:
        for part in parts[:-1]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            child = os.open(part, directory, dir_fd=parent)
            os.close(parent)
            parent = child
        flags = os.O_RDWR if edit or create else os.O_RDONLY
        if create:
            flags |= os.O_CREAT
        fd = os.open(
            parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent
        )
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_size <= MAX_FILE
        )
        yield fd
    finally:
        os.close(fd)


def shell(script, stdin=subprocess.DEVNULL):
    output = subprocess.check_output(
        ["/bin/sh", "-euc", script],
        stdin=stdin,
        stderr=subprocess.DEVNULL,
        env={
            "PATH": "/usr/bin:/bin",
            "AET_INSTANCE": os.environ.get("AET_INSTANCE", ""),
        },
        timeout=1,
    )
    require(len(output) <= 256)
    return output.decode().removesuffix("\n")


def contents(fd):
    data = os.read(fd, MAX_FILE + 1)
    require(len(data) == os.fstat(fd).st_size <= MAX_FILE)
    return data


def file_index():
    items = []
    count = 0

    def visit(directory, prefix):
        nonlocal count
        for name in sorted(os.listdir(directory)):
            count += 1
            path = prefix + name
            require(count <= 256 and len(path.encode()) <= 256 and path.count("/") < 16)
            mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                child = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                try:
                    visit(child, path + "/")
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode):
                with work_file(path) as fd:
                    data = contents(fd)
                items.append({"path": path, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})

    root = os.open(".", os.O_DIRECTORY)
    try:
        visit(root, "")
    finally:
        os.close(root)
    return {"files": items}


def limited_command(data, name, timeout_ms):
    commands = {"sha256": "sha256sum", "sort": "sort", "count_lines": "wc"}
    require(name in commands and type(timeout_ms) is int and 1 <= timeout_ms <= 2000)
    args = ["/usr/bin/" + commands[name]]
    if name == "count_lines":
        args.append("-l")
    try:
        result = subprocess.run(
            args, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, env={"LC_ALL": "C"}, timeout=timeout_ms / 1000,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "stdout": "", "truncated": False}
    output = result.stdout
    if name == "sha256":
        output = output.removesuffix(b"  -\n")
    text = output.decode()
    response = {"status": "ok", "stdout": text[:4096], "truncated": len(text) > 4096}
    if response["truncated"]:
        require(len(output) <= MAX_FILE)
        path = "result-" + os.urandom(16).hex() + ".txt"
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            require(os.write(fd, output) == len(output))
        finally:
            os.close(fd)
        response["output"] = {"path": path, "sha256": hashlib.sha256(output).hexdigest(), "bytes": len(output)}
    return response


def files(operation, **fields):
    if operation == "list" and not fields:
        return file_index()
    path, expected = fields.pop("path"), fields.pop("sha256")
    require(isinstance(path, str) and isinstance(expected, str) and len(expected) == 64)
    with work_file(path, edit=operation == "edit") as fd:
        data = contents(fd)
        if hashlib.sha256(data).hexdigest() != expected:
            return {"status": "conflict"}
        if operation == "command" and fields.keys() == {"command", "timeout_ms"}:
            return limited_command(data, fields["command"], fields["timeout_ms"])
        lines = data.decode().splitlines(keepends=True)
        if operation == "read" and fields.keys() == {"start", "lines"}:
            start, size = fields["start"], fields["lines"]
            require(type(start) is int and 1 <= start <= len(lines) + 1)
            require(type(size) is int and 1 <= size <= 1000)
            end = start - 1 + size
            text = "".join(lines[start - 1:end])
            require(len(text) <= 32768)
            return {"text": text, "start": start, "total": len(lines),
                    "has_more": end < len(lines), "sha256": expected}
        if operation == "search" and fields.keys() == {"query"}:
            query = fields["query"]
            require(isinstance(query, str) and 1 <= len(query) <= 256)
            matches = [n for n, line in enumerate(lines, 1) if query in line]
            return {"matches": matches[:256], "has_more": len(matches) > 256, "sha256": expected}
        if operation == "edit" and fields.keys() == {"line", "before", "after"}:
            number, old, new = fields["line"], fields["before"], fields["after"]
            require(type(number) is int and number >= 1)
            require(isinstance(old, str) and isinstance(new, str))
            require(len(new) <= 32768 and "\0" not in new and (new + "x").splitlines() == [new + "x"])
            matches = [n for n, line in enumerate(lines, 1) if line.rstrip("\r\n") == old]
            if matches != [number]:
                return {"status": "conflict"}
            lines[number - 1] = new + lines[number - 1][len(old):]
            payload = "".join(lines).encode()
            require(len(payload) <= MAX_FILE and os.pwrite(fd, payload, 0) == len(payload))
            os.ftruncate(fd, len(payload))
            return {"sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}
    raise ValueError


def command(request):
    match request:
        case {"op": "files", "operation": operation, **fields}:
            return files(operation, **fields)
        case {"op": "write", "path": str(path), "data": str(data)} if len(request) == 3:
            payload = base64.b64decode(data, validate=True)
            require(len(payload) <= MAX_FILE)
            with work_file(path, create=True) as fd:
                # Truncate only after fstat has ruled out hard links.
                require(os.write(fd, payload) == len(payload))
                os.ftruncate(fd, len(payload))
                os.lseek(fd, 0, os.SEEK_SET)
                content = os.read(fd, MAX_FILE + 1)
            require(content == payload)
            return {
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "head": base64.b64encode(content[:16]).decode(),
                **usage(),
            }
        case {"op": "read", "path": str(path)} if len(request) == 2:
            with work_file(path) as fd:
                content = os.read(fd, MAX_FILE + 1)
                require(len(content) == os.fstat(fd).st_size <= MAX_FILE)
            return {"data": base64.b64encode(content).decode()}
        case {"op": "shell", "command": "pwd"} if len(request) == 2:
            return {"stdout": shell("pwd")}
        case {"op": "shell", "command": "instance"} if len(request) == 2:
            return {"stdout": shell('printf %s "$AET_INSTANCE"')}
        case {"op": "shell", "command": "sha256", "path": str(path)} if (
            len(request) == 3
        ):
            with work_file(path) as fd:
                digest = shell("exec sha256sum", fd).removesuffix("  -")
            require(len(digest) == 64)
            return {"stdout": digest}
        case _:
            raise ValueError


def unique_object(pairs):
    obj = dict(pairs)
    require(len(pairs) == len(obj))
    return obj


def agent_session(report):
    """Import the offline dependencies only in the pinned agent image."""
    import asyncio

    # NumPy's default BLAS pool can exhaust all 32 PIDs during import.
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    from agentscope import __version__
    from agentscope.agent import Agent, InjectionConfig, ReActConfig
    from agentscope.credential import CredentialBase
    from agentscope.event import (
        ExternalExecutionResultEvent,
        ReplyEndEvent,
        RequireExternalExecutionEvent,
        ToolResultEndEvent,
    )
    from agentscope.formatter import OpenAIChatFormatter
    from agentscope.message import TextBlock, ToolCallBlock, ToolResultBlock, UserMsg
    from agentscope.model import ChatModelBase, ChatResponse
    from agentscope.permission import PermissionBehavior, PermissionDecision
    from agentscope.state import AgentState
    from agentscope.tool import ToolBase, Toolkit

    del os.environ["OPENBLAS_NUM_THREADS"]
    require(__version__ == "2.0.13")
    report.update(agentscope=__version__, external_execution=1, **usage())

    def checked(value, limit=32000, *, blank=False):
        require(
            isinstance(value, str) and (blank or value.strip()) and "\0" not in value
        )
        require(len(value) <= limit and len(value.encode()) <= 128000)
        return value

    class ExternalTool(ToolBase):
        """Only request a platform decision. There is no local implementation."""

        is_read_only = True
        is_external_tool = True
        # Only collect external decisions together. Actual execution policy
        # and every downstream call stay in the trusted driver.
        is_concurrency_safe = True

        def __init__(self, definition):
            super().__init__()
            require(
                isinstance(definition, dict) and definition.get("type") == "function"
            )
            fn = definition["function"]
            require(isinstance(fn, dict) and fn["parameters"]["type"] == "object")
            self.name = checked(fn["name"], 128)
            self.description = checked(fn["description"])
            # A parameter schema here would let the framework coerce or correct
            # model inputs before the platform can verify and authorize them.
            self.input_schema = {"type": "object", "properties": {}}

        async def check_permissions(self, tool_input, context):
            return PermissionDecision(
                behavior=PermissionBehavior.ALLOW, message="Delegate to platform"
            )

    class PlatformModel(ChatModelBase):
        def __init__(self):
            super().__init__(
                CredentialBase(),
                "platform",
                self.Parameters(),
                stream=False,
                max_retries=0,
                # Bound this transport above the maximum frame. The actual
                # model window and summaries are checked outside the guest.
                context_size=1024 * 1024,
            )
            self.formatter = OpenAIChatFormatter()

        def prepare(self):
            self.prompt = asyncio.get_running_loop().create_future()
            self.answer = asyncio.get_running_loop().create_future()

        async def __call__(self, messages, **kwargs):
            require(not self.prompt.done())
            system, user, *history = messages
            require(system.role == "system" and user.role == "user")
            (block,) = user.content
            require(isinstance(block, TextBlock))
            require(history == agent.state.context[1:])
            self.prompt.set_result(block.text)
            return ChatResponse(content=await self.answer, is_last=True)

    task = None
    agent = None
    names = set()

    async def drive(inputs, consumed):
        events = []
        async for event in agent.reply_stream(inputs):
            if isinstance(event, ToolResultEndEvent):
                require(
                    event.reply_id == agent.state.reply_id and event.state == "success"
                )
                consumed.append(event.tool_call_id)
            elif isinstance(event, (RequireExternalExecutionEvent, ReplyEndEvent)):
                events.append(event.model_dump(mode="json"))
        # AgentScope can turn cancellation into a final interrupted event.
        # A cancelled drive has no completed result to validate or publish.
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        if len(events) > 1:
            require(
                all(
                    e["type"] == "REQUIRE_EXTERNAL_EXECUTION"
                    and e["reply_id"] == agent.state.reply_id
                    for e in events
                )
            )
            submitted = [call for e in events for call in e["tool_calls"]]
            pending = agent.state.get_awaiting_tool_calls(agent.name)
            order = {call.id: i for i, call in enumerate(pending)}
            submitted.sort(key=lambda c: order[c["id"]])
            require(submitted == [c.model_dump(mode="json") for c in pending])
            events = [{**events[0], "tool_calls": submitted}]
        (event,) = events
        require(event["reply_id"] == agent.state.reply_id)
        if event["type"] == "REPLY_END":
            require(event["finished_reason"] == "completed")
        return event

    async def begin(inputs):
        nonlocal task
        model = agent.model
        model.prepare()
        consumed = []
        task = asyncio.create_task(drive(inputs, consumed))
        await asyncio.wait([model.prompt, task], return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            await task
            raise ValueError
        return {"kind": "model", "message": model.prompt.result()}, consumed

    async def exchange(request):
        nonlocal agent, names
        if request.get("op") in ("files", "read") or (agent is None and request.get("op") == "write"):
            return command(request)
        if request.keys() in (
            {"op", "name", "instructions", "message"},
            {"op", "name", "instructions", "message", "tools"},
            {"op", "name", "instructions", "message", "tools", "agent_state"},
        ):
            require(request["op"] == "infer" and agent is None)
            message = UserMsg(name="user", content=checked(request["message"]))
            definitions = request.get("tools", [])
            require(isinstance(definitions, list))
            tools = [ExternalTool(t) for t in definitions]
            names = {tool.name for tool in tools}
            require(len(names) == len(tools))
            state = (
                AgentState.model_validate(request["agent_state"])
                if "agent_state" in request
                else None
            )
            if state is not None:
                pending = state.get_awaiting_tool_calls(request["name"])
                require(
                    pending and all(p.name in names for p in pending) and state.reply_id
                )
                user, _ = state.context
                (question,) = user.content
                require(
                    user.role == user.name == "user" and isinstance(question, TextBlock)
                )
                require(question.text == request["message"])
            agent = Agent(
                checked(request["name"], 256),
                checked(request["instructions"], 4096),
                PlatformModel(),
                toolkit=Toolkit(tools=tools),
                react_config=ReActConfig(max_iters=2**31 - 1 if tools else 1),
                injection_config=InjectionConfig(inject_runtime_state=False),
                state=state,
            )
            if state is not None:
                if len(pending) == 1:
                    return {"reply_id": state.reply_id, "call_id": pending[0].id}
                return {"reply_id": state.reply_id, "call_ids": [p.id for p in pending]}
            prompt, consumed = await begin(message)
            require(not consumed)
            return prompt
        if request.get("op") == "feedback":
            require(request.keys() == {"op", "reply_id", "results"})
            require(agent is not None and (task is None or task.done()))
            require(request["reply_id"] == agent.state.reply_id)
            calls = agent.state.get_awaiting_tool_calls(agent.name)
            results = request["results"]
            require(calls and isinstance(results, list) and len(calls) == len(results))
            for call, result in zip(calls, results, strict=True):
                require(isinstance(result, dict))
                require(result.keys() == {"role", "tool_call_id", "content"})
                require(result["role"] == "tool" and result["tool_call_id"] == call.id)
            prompt, consumed = await begin(
                ExternalExecutionResultEvent(
                    reply_id=agent.state.reply_id,
                    execution_results=[
                        ToolResultBlock(
                            id=call.id,
                            name=call.name,
                            output=checked(result["content"]),
                            state="success",
                        )
                        for call, result in zip(calls, results, strict=True)
                    ],
                )
            )
            require(consumed == [call.id for call in calls])
            return {
                **prompt,
                "reply_id": agent.state.reply_id,
                "agent_state": agent.state.model_dump(mode="json"),
                "consumed": consumed,
            }
        require(request.get("op") == "complete")
        require(
            request.keys()
            == ({"op", "text", "tool_calls"} if names else {"op", "text"})
        )
        require(task is not None and not task.done() and not agent.model.answer.done())
        text = request["text"]
        calls = request.get("tool_calls", [])
        require(isinstance(calls, list))
        blocks = (
            [] if text == "" else [TextBlock(text=checked(text, blank=bool(calls)))]
        )
        for item in calls:
            fn = item["function"]
            require(item["type"] == "function" and fn["name"] in names)
            blocks.append(
                ToolCallBlock(id=item["id"], name=fn["name"], input=fn["arguments"])
            )
        require(blocks)
        agent.model.answer.set_result(blocks)
        event = await task
        require(
            event["type"] == ("REQUIRE_EXTERNAL_EXECUTION" if calls else "REPLY_END")
        )
        return {
            "kind": "candidate",
            "text": text,
            "agent_state": agent.state.model_dump(mode="json"),
            "reply_id": agent.state.reply_id,
            **({"event": event} if names else {}),
        }

    # The reply stays suspended while the outer loop handles watchdog pings.
    with asyncio.Runner() as runner:
        serve(report, lambda req: runner.run(exchange(req)))


def main():
    signal.signal(signal.SIGALRM, lambda *_: os._exit(124))
    signal.setitimer(signal.ITIMER_REAL, 10)
    report = ready(sys.argv[1])
    if sys.argv[2:] == ["agent"]:
        agent_session(report)
    else:
        require(len(sys.argv) == 2)
        serve(report, command)


def serve(report, dispatch):
    print(json.dumps(report), flush=True)
    active = False
    while line := sys.stdin.buffer.readline(MAX_LINE + 1):
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            print('{"error":"denied"}', flush=True)
            return
        try:
            request = json.loads(line.decode(), object_pairs_hook=unique_object)
            require(isinstance(request, dict))
            if request.get("op") == "ping":
                require(request.keys() == {"op", "ttl"})
                ttl = request["ttl"]
                require(type(ttl) in (int, float) and 0 < ttl <= 5)
                signal.setitimer(signal.ITIMER_REAL, ttl)
                active = True
                result = {"ok": True}
            else:
                require(active)
                result = dispatch(request)
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            RecursionError,
            subprocess.SubprocessError,
        ):
            result = {"error": "denied"}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        os._exit(1)
