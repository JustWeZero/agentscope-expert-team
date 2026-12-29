#!/bin/sh
# Run from trusted media. Keep mutable configuration outside this directory.
set -eu
umask 077
fail() { echo "$*" >&2; exit 1; }
usage='Usage: sh install.sh verify [amd64|arm64] | import | prepare DIR | start DIR'
action=${1:-}
case "$action" in
    verify) [ "$#" -le 2 ] || fail "$usage" ;;
    import) [ "$#" -eq 1 ] || fail "$usage" ;;
    prepare|start) [ "$#" -eq 2 ] && [ -n "$2" ] || fail "$usage"
        case "$2" in /*) state=$2 ;; *) state=$PWD/$2 ;; esac ;;
    *) fail "$usage" ;;
esac
cd "$(dirname "$0")"
case "$(uname -m)" in
    x86_64) host=amd64 ;;
    aarch64|arm64) host=arm64 ;;
    *) fail "Unsupported host" ;;
esac
expected=$host
if [ "$action" = verify ]; then expected=${2:-$host}; fi
arch=$(cat platform)
[ "$arch" = "$expected" ] || fail "Expected $expected, found $arch"
case "$arch" in
    amd64) tag=p6.0 ;;
    arm64) tag=p6.0-arm64 ;;
    *) fail "Unsupported platform" ;;
esac

# Validate the complete inventory before even inspecting the local installation.
names='postgres rustfs runner app web'
for file in platform images.tsv configure.sh compose.yaml backup.sh release.sh install.sh install.md \
    onboarding.md restore.md upgrade.md operations.md field.sh \
    dependencies/requirements.txt dependencies/requirements-runner.lock \
    dependencies/package-lock.json dependencies/docker-cli.txt api/openapi.json api/index.html \
    examples/workflow.py examples/workflow.mjs examples/workflow.sh examples/nginx.conf; do
    awk -v file="$file" '$2 == file {ok++} END {exit ok != 1}' SHA256SUMS || fail "Missing $file in SHA256SUMS"
done
[ "$(cut -f1 images.tsv | paste -sd ' ' -)" = "$names" ] || fail "Incomplete image list"
while read -r name ref id size config; do
    [ "$ref" = "aet/$name:$tag" ] || fail "Wrong tag for $name"
    printf '%s\n' "$id" | grep -Eq '^sha256:[0-9a-f]{64}$' || fail "Invalid ID for $name"
    printf '%s\n' "$config" | grep -Eq '^sha256:[0-9a-f]{64}$' || fail "Invalid config for $name"
    [ -f "$name.tar" ] && [ "$(wc -c < "$name.tar")" = "$size" ] || fail "Missing or truncated $name.tar"
    awk -v file="$name.tar" '$2 == file {ok++} END {exit ok != 1}' SHA256SUMS || fail "Unchecked $name.tar"
done < images.tsv
sha256sum --strict --check SHA256SUMS
[ "$action" != verify ] || exit 0

[ "$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}')" = "linux/$arch" ] || fail "Wrong Docker platform"
docker compose version
if [ "$action" != import ]; then
    if [ -f "$state/.env" ]; then
        grep -Fxq "AET_ARCH=$arch" "$state/.env" &&
            grep -Fxq "AET_VERSION=$tag" "$state/.env" || fail "Different deployment in $state"
    fi
    for file in compose.yaml configure.sh backup.sh release.sh; do
        if [ -e "$state/$file" ]; then
            cmp -s "$state/$file" "$file" || fail "Different release in $state, follow the upgrade procedure"
        fi
    done
fi
inspect() { docker image inspect --platform "linux/$arch" --format '{{.Id}}' "$1"; }
while read -r name ref id size config; do
    if docker image inspect "$ref" >/dev/null 2>&1; then
        [ "$(inspect "$ref")" = "$id" ] || fail "Conflicting local image $ref"
    fi
done < images.tsv
while read -r name ref id size config; do
    if [ "$(inspect "$ref" 2>/dev/null || :)" = "$id" ]; then
        echo "Present $ref"
    else
        docker image load -i "$name.tar"
        [ "$(inspect "$ref")" = "$id" ] || fail "Load failed for $ref"
        echo "Imported $ref"
    fi
done < images.tsv
[ "$action" != import ] || exit 0

mkdir -p "$state"
for file in compose.yaml configure.sh backup.sh release.sh; do
    if [ ! -e "$state/$file" ]; then
        cp "$file" "$state/$file.tmp.$$"
        mv "$state/$file.tmp.$$" "$state/$file"
    fi
done
cd "$state"
sh configure.sh "$arch"
[ "$action" != prepare ] || exit 0
# On a retry the original .env takes precedence over first-run defaults.
unset AET_PORT AET_VERSION AET_ARCH
docker compose -f compose.yaml up -d --wait --wait-timeout 300 --pull never --no-build
docker compose -f compose.yaml exec -T web curl -fsS --retry 6 --retry-delay 2 http://127.0.0.1:8080/aet/readyz
echo
docker compose -f compose.yaml ps
