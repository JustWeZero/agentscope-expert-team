"""P1-15c on local Qwen. Keep the four-step summary and request-count assertions."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/P1-15/c"))
import onsite_c

if __name__ == "__main__":
    if onsite_c.deepseek_file() is not None or not os.getenv("AET_TEST_VLLM_PORT"):
        raise SystemExit("Use an isolated checkout with only a local vLLM endpoint")
    # Pad only the prior turn so the compacted tool result crosses 70% of 2048.
    history = onsite_c.history_question
    onsite_c.history_question = lambda mode: history(mode) + " ping" * 145
    measure = onsite_c.runner.prompt_size

    async def record_size(broker, route, expert, prompt, limit):
        size = await measure(broker, route, expert, prompt, limit)
        onsite_c.emit("tokens", size=size, context=limit, history=len(prompt.history))
        return size

    onsite_c.runner.prompt_size = record_size
    onsite_c.run("live", ["A", "B"], False)
