#!/usr/bin/env bash
# Optional Windows developer service. The model and vLLM image stay on the workstation.
set -euo pipefail
umask 077
cd "$2"
name="$(basename "$PWD")-qwen"
model="$HOME/work/models/Qwen3.5-9B"
case "$1" in
    configure)
        if [[ ! -s secrets/qwen-key ]]; then
            grep -Fxq "AET_MODEL_TARGETS='[]'" .env && [[ ! -s secrets/ca.pem ]] || {
                echo "Existing model configuration. Use a separate project." >&2
                exit 1
            }
            openssl rand -hex 32 > secrets/qwen-key
        fi
        if [[ ! -s secrets/qwen-cert ]]; then
            openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=qwen \
                -addext subjectAltName=DNS:qwen -keyout secrets/qwen-private \
                -out secrets/qwen-cert 2>/dev/null
        fi
        if [[ -s secrets/ca.pem ]]; then
            cmp -s secrets/qwen-cert secrets/ca.pem || { echo "Existing CA differs" >&2; exit 1; }
        else
            cp secrets/qwen-cert secrets/ca.pem
        fi
        sed -i "s|^AET_MODEL_TARGETS='\[\]'$|AET_MODEL_TARGETS='[{\"id\":\"intranet\",\"label\":\"Qwen\",\"base\":\"https://qwen:8000/v1\",\"networks\":[\"172.16.0.0/12\",\"192.168.0.0/16\"],\"ca_file\":\"/run/secrets/ca.pem\"}]'|" .env
        exit 0 ;;
    stop)
        if [[ $(docker inspect -f '{{index .Config.Labels "aet.demo"}}' "$name" 2>/dev/null || :) == "$PWD" ]]; then
            docker stop "$name"
        fi
        exit 0 ;;
    start) ;;
    *) exit 2 ;;
esac

if [[ $(docker inspect -f '{{index .Config.Labels "aet.demo"}}' "$name" 2>/dev/null || :) != "$PWD" ]]; then
    image=sha256:690e6f539ad5745f0637f6eb0aff180733778e80c3a15fbed66952b131456aa2
    manifest=sha256:c2e25b009b8319d13555ef770547208444d6d5d8ab6eed6ef407871863a32ec1
    if ! docker image inspect "$image" >/dev/null 2>&1; then image=$manifest; fi
    [[ $(docker image inspect --platform linux/amd64 --format '{{.Descriptor.digest}}' "$image") == "$manifest" ]]
    docker run -d --rm --pull never --name "$name" --label "aet.demo=$PWD" \
        --network "$(basename "$PWD")_default" --network-alias qwen \
        --gpus all --shm-size 1g -e HF_HUB_OFFLINE=1 -e VLLM_NO_USAGE_STATS=1 -e DO_NOT_TRACK=1 \
        --mount "type=bind,src=$model,dst=/model,readonly" \
        --mount "type=bind,src=$PWD/secrets/qwen-key,dst=/run/key,readonly" \
        --mount "type=bind,src=$PWD/secrets/qwen-private,dst=/run/private,readonly" \
        --mount "type=bind,src=$PWD/secrets/qwen-cert,dst=/run/cert,readonly" \
        --entrypoint /bin/bash "$image" -ec '
            export VLLM_API_KEY=$(cat /run/key)
            test -n "$VLLM_API_KEY"
            exec vllm serve "$@"
        ' serve /model --served-model-name Qwen3.5-9B --ssl-keyfile /run/private --ssl-certfile /run/cert \
        --language-model-only --enforce-eager --max-model-len 2048 --max-num-seqs 1 \
        --max-num-batched-tokens 512 --gpu-memory-utilization 0.79 --quantization fp8_per_tensor \
        --enable-request-id-headers --reasoning-parser qwen3 --enable-auto-tool-choice \
        --tool-call-parser qwen3_coder --default-chat-template-kwargs '{"enable_thinking":false}'
fi
for i in {1..240}; do
    docker inspect "$name" >/dev/null
    if docker exec "$name" curl -fSs --cacert /run/cert https://qwen:8000/health >/dev/null 2>&1; then exit 0; fi
    sleep 3
done
echo "Qwen did not become healthy" >&2
exit 1
