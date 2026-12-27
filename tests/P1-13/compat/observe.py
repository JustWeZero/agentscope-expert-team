"""Read only whitelisted vLLM counters and status. Never archive raw container logs."""

import argparse
import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import httpx


def command(*args):
    return subprocess.check_output(args, text=True, encoding="utf8").strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("container")
    parser.add_argument("stage")
    args = parser.parse_args()
    cid = args.container
    assert re.fullmatch("aet-qwen-[a-f0-9]{12}", cid)

    def inspect(field):
        return command("docker", "inspect", "--format", field, cid)

    assert inspect('{{index .Config.Labels "aet.qwen"}}') == cid
    port = int(os.environ["AET_TEST_VLLM_PORT"])
    assert command("docker", "port", cid, "8000/tcp") == f"127.0.0.1:{port}"
    assert (
        inspect('{{range .Mounts}}{{if eq .Destination "/model"}}{{.RW}}{{end}}{{end}}')
        == "false"
    )
    logs = subprocess.run(
        ["docker", "logs", cid],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=True,
    ).stdout
    posts = re.findall(rb'POST /v1/chat/completions HTTP/[\d.]+" (\d+)', logs)
    key = Path(os.environ["AET_TEST_VLLM_KEY_FILE"]).read_text("ascii").strip()
    counts = {}
    with httpx.Client(
        base_url=f"http://127.0.0.1:{port}", trust_env=False, follow_redirects=False
    ) as client:
        assert client.get("/health").status_code == 200
        metrics = (
            client.get("/metrics", headers={"Authorization": "Bearer " + key})
            .raise_for_status()
            .text
        )
        for line in metrics.splitlines():
            name = line.partition("{")[0]
            if name not in {
                "vllm:request_success_total",
                "vllm:prompt_tokens_total",
                "vllm:generation_tokens_total",
                "vllm:num_requests_running",
                "vllm:num_requests_waiting",
            }:
                continue
            reason = re.search(r'finished_reason="([a-z_]+)"', line)
            if reason:
                name += "." + reason.group(1)
            counts[name] = counts.get(name, 0) + float(line.rsplit(" ", 1)[-1])
    record = {
        "stage": args.stage,
        "utc": datetime.now(UTC).isoformat(),
        "cid": inspect("{{.Id}}"),
        "image": inspect("{{.Image}}"),
        "flags": json.loads(inspect("{{json .Config.Cmd}}"))[3:],
        "loopback_port": port,
        "weights_read_only": True,
        "key_in_logs": key.encode() in logs,
        "gpu": command(
            "nvidia-smi",
            "--query-gpu=name,driver_version,memory.used,memory.total",
            "--format=csv,noheader",
        ),
        "http_status": [int(n) for n in posts],
        "metrics": counts,
    }
    line = json.dumps(record)
    if key in line:
        raise RuntimeError("credential in metadata")
    print(line)


if __name__ == "__main__":
    main()
