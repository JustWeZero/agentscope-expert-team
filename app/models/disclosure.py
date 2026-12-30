"""Public names only. A deployment route and its credentials stay with the broker."""

from app.models.network import targets

UNKNOWN = "模型服务尚未确认"
PREFIX = "模型服务 · "


def service_name(provider, model, *, base=None):
    target = targets().get(provider)
    if provider == "deepseek":
        label = "DeepSeek"
    elif target and (base is None or target.base == base):
        label = target.label.strip()
    elif provider == "local-vllm":
        label = "本地 vLLM"
    else:
        return None
    if label:
        return PREFIX + label + (f" · {model}" if model else "")
