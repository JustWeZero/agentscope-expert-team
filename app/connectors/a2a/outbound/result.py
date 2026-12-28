"""Reduce one response stream. A new subscription starts with a fresh task snapshot."""

import base64
import re
from dataclasses import dataclass, field
from io import BytesIO

from PIL import Image

from .card import TEXT
from .transport import WireError

MAX_FILE = 1024**2
MEDIA = (*TEXT, "image/png", "image/jpeg")
STATES = {f"TASK_STATE_{state.upper()}": state for state in (
    "submitted", "working", "input_required", "auth_required", "completed", "canceled", "failed", "rejected"
)}
ACTIVE = ("submitted", "working")


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.:-]{1,256}", value) or value in (".", ".."):
        raise WireError("a2a_identifier")
    return value


@dataclass(frozen=True)
class Attachment:
    name: str
    media_type: str
    content: bytes = field(repr=False)

    def validate(self, modes, token):
        if (self.media_type not in MEDIA or self.media_type not in modes or len(self.content) > MAX_FILE
                or not self.name.strip() or self.name in (".", "..") or len(self.name) > 160
                or re.search(r"[\\/:\x00-\x1f]", self.name)
                or (token and (token in self.name or token.encode() in self.content))):
            raise WireError("a2a_attachment")
        try:
            if self.media_type in TEXT:
                if "\0" in self.content.decode("utf-8"):
                    raise ValueError
                return
            with Image.open(BytesIO(self.content), formats=["PNG", "JPEG"]) as image:
                if (image.get_format_mimetype() != self.media_type or image.width * image.height > 25_000_000
                        or getattr(image, "n_frames", 1) != 1):
                    raise ValueError
                image.verify()
            with Image.open(BytesIO(self.content), formats=["PNG", "JPEG"]) as image:
                image.load()
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
            raise WireError("a2a_attachment") from None


@dataclass(frozen=True)
class Result:
    state: str
    text: str = field(default="", repr=False)
    task_id: str | None = None
    context_id: str | None = None
    question_id: str | None = None
    attachments: tuple[Attachment, ...] = ()
    first_frame_ms: float | None = None


def _parts(obj):
    parts = obj["parts"]
    if not isinstance(parts, list) or not parts:
        raise WireError("a2a_parts")
    for part in parts:
        if not isinstance(part, dict) or len(part.keys() & {"text", "raw", "data", "url"}) != 1:
            raise WireError("a2a_parts")
    return parts


@dataclass
class Assembly:
    task_id: str | None
    context_id: str | None
    modes: set[str]
    token: str | None = field(repr=False)
    current: Result | None = None
    first_frame_ms: float | None = None
    artifacts: dict[str, list] = field(default_factory=dict)
    unfinished: set[str] = field(default_factory=set)
    closed: set[str] = field(default_factory=set)

    def _identity(self, task_id, context_id):
        if self.task_id is not None and self.task_id != task_id:
            raise WireError("a2a_task")
        if self.context_id is not None and self.context_id != context_id:
            raise WireError("a2a_context")
        self.task_id, self.context_id = identifier(task_id), identifier(context_id)

    def _update(self, update):
        artifact = update["artifact"]
        key = identifier(artifact["artifactId"])
        append, last = update.get("append", False), update.get("lastChunk")
        if type(append) is not bool or ("lastChunk" in update and type(last) is not bool):
            raise WireError("a2a_artifact")
        if append:
            if key not in self.artifacts or key in self.closed:
                raise WireError("a2a_artifact")
            self.artifacts[key].extend(_parts(artifact))
        else:
            self.artifacts[key] = _parts(artifact)
            self.closed.discard(key)
            self.unfinished.discard(key)
        if last:
            self.unfinished.discard(key)
            self.closed.add(key)
        elif last is False:
            self.unfinished.add(key)

    def _content(self, parts):
        text = []
        files = {}
        for part in parts:
            if "text" in part and isinstance(part["text"], str):
                if part.get("mediaType", "text/plain") not in TEXT:
                    raise WireError("a2a_modes")
                text.append(part["text"])
            elif "raw" in part and part.get("mediaType") in self.modes:
                key = (part["filename"], part["mediaType"])
                files.setdefault(key, bytearray()).extend(base64.b64decode(part["raw"], validate=True))
            else:
                raise WireError("a2a_parts")
        attachments = []
        for (name, mime), content in files.items():
            item = Attachment(name, mime, bytes(content))
            item.validate(self.modes, self.token)
            attachments.append(item)
        return "".join(text), attachments

    def accept(self, frame, *, direct):
        if direct:
            frame = {"task": frame}
        kinds = frame.keys() & {"task", "message", "statusUpdate", "artifactUpdate"}
        if len(kinds) != 1:
            raise WireError("a2a_response")
        kind, = kinds
        obj = frame[kind]
        if kind == "message":
            if self.current or self.task_id or obj.get("taskId"):
                raise WireError("a2a_task")
            if obj.get("contextId") is not None:
                self.context_id = self.context_id or identifier(obj["contextId"])
            status = {"state": "TASK_STATE_COMPLETED", "message": obj}
        elif kind == "task":
            if self.current:
                raise WireError("a2a_task")
            self._identity(obj["id"], obj["contextId"])
            for artifact in obj.get("artifacts", []):
                key = identifier(artifact["artifactId"])
                if key in self.artifacts:
                    raise WireError("a2a_artifact")
                self.artifacts[key] = _parts(artifact)
            status = obj["status"]
        else:
            if not self.current:
                raise WireError("a2a_task")
            self._identity(obj["taskId"], obj["contextId"])
            if kind == "artifactUpdate":
                self._update(obj)
                return None
            status = obj["status"]

        state = STATES[status["state"]]
        text, files, question = "", [], None
        if "message" in status:
            message = status["message"]
            if (message["role"] != "ROLE_AGENT" or message.get("taskId", self.task_id) != self.task_id
                    or message.get("contextId", self.context_id) != self.context_id):
                raise WireError("a2a_message")
            message_id = identifier(message["messageId"])
            text, files = self._content(_parts(message))
            if state == "input_required":
                question = message_id
        if state == "input_required" and not (question and text.strip()):
            raise WireError("a2a_question")
        if state == "completed":
            if self.unfinished:
                raise WireError("a2a_incomplete")
            outputs = []
            for parts in self.artifacts.values():
                content, attached = self._content(parts)
                if content:
                    outputs.append(content)
                files.extend(attached)
            text = "\n".join(outputs) or text
        if self.token and self.token in text:
            raise WireError("a2a_response")
        self.current = Result(state, text, self.task_id, self.context_id, question,
                              tuple(files) if state == "completed" else (), self.first_frame_ms)
        return self.current
