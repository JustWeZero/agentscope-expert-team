#!/usr/bin/env bash
set -euo pipefail
model=/home/lzj/work/models/Qwen3.5-9B
key=$(realpath -e "$1")
name=$2
[[ -s "$key" && -d "$model" && "$name" =~ ^aet-qwen-[a-f0-9]{12}$ ]]
index=sha256:690e6f539ad5745f0637f6eb0aff180733778e80c3a15fbed66952b131456aa2
manifest=sha256:c2e25b009b8319d13555ef770547208444d6d5d8ab6eed6ef407871863a32ec1
image=$index
if ! docker image inspect "$image" >/dev/null 2>&1; then
    image=$manifest
fi
[[ $(docker image inspect --platform linux/amd64 --format '{{.Descriptor.digest}}' "$image") == "$manifest" ]] || {
    echo 'vLLM image digest differs from the tested linux/amd64 build.' >&2
    exit 1
}
docker run --detach --pull never --platform linux/amd64 \
    --name "$name" --label "aet.qwen=$name" \
    --gpus all --shm-size 1g --publish 127.0.0.1::8000 \
    --mount "type=bind,src=$model,dst=/model,readonly" \
    --mount "type=bind,src=$key,dst=/run/vllm-key,readonly" \
    -e HF_HUB_OFFLINE=1 -e VLLM_NO_USAGE_STATS=1 -e DO_NOT_TRACK=1 \
    --entrypoint /bin/bash "$image" -ec '
        IFS= read -r VLLM_API_KEY </run/vllm-key
        test -n "$VLLM_API_KEY"
        export VLLM_API_KEY
        exec vllm serve "$@"
    ' serve /model --served-model-name Qwen3.5-9B \
    --language-model-only --enforce-eager --max-model-len 2048 \
    --max-num-seqs 1 --max-num-batched-tokens 512 \
    --gpu-memory-utilization 0.79 --quantization fp8_per_tensor \
    --enable-request-id-headers --reasoning-parser qwen3 \
    --enable-auto-tool-choice --tool-call-parser qwen3_coder \
    --default-chat-template-kwargs '{"enable_thinking":false}'
