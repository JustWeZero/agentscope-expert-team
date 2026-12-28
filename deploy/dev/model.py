"""Real model for local development. Never load unrelated database settings."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.models.broker import CHAT, ENDPOINT

ROOT = Path(__file__).resolve().parents[2]
SETTING = "AET_DEEPSEEK_KEY_FILE"


def deepseek_file():
    value = os.environ.get(SETTING)
    env = ROOT / ".env"
    if value is None and env.is_file():
        for line in env.read_text("utf-8-sig").splitlines():
            name, sep, path = line.partition("=")
            if sep and name.strip() == SETTING:
                value = path.strip().strip('"').strip("'")
    if value is None:
        return None
    if not Path(value).is_absolute():
        raise SystemExit("请为 DeepSeek 配置绝对密钥文件路径。")
    return Path(value)


@dataclass(frozen=True)
class LiveModel:
    provider: str
    base: str
    model: str
    secret: str = field(repr=False)

    @property
    def target(self):
        label = "DeepSeek 官方" if self.provider == "deepseek" else "本机验证"
        return {"id": self.provider, "label": label, "base": self.base}


def live_model(key_file=None):
    path = Path(key_file) if key_file is not None else deepseek_file()
    if path is not None:
        provider, base, model = (
            "deepseek",
            ENDPOINT.removesuffix(CHAT),
            "deepseek-flash",
        )
    else:
        port = int(os.environ["AET_TEST_VLLM_PORT"])
        if not 1024 <= port <= 65535:
            raise SystemExit("本机模型端口无效。")
        path = Path(os.environ["AET_TEST_VLLM_KEY_FILE"])
        provider, base, model = (
            "local-vllm",
            f"http://127.0.0.1:{port}/v1",
            "Qwen3.5-9B",
        )
    try:
        key = path.read_text("utf-8-sig").strip()
    except (OSError, UnicodeError):
        raise SystemExit("无法读取模型密钥文件。") from None
    if not re.fullmatch(r"[!-~]{12,4096}", key):
        raise SystemExit("模型密钥文件格式无效。")
    return LiveModel(provider, base, model, key)


if __name__ == "__main__":
    print("deepseek" if deepseek_file() is not None else "local-vllm")
