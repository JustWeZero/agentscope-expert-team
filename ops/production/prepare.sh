#!/bin/sh
# Connected Linux build machine only. Use a native builder or configured binfmt.
set -eu
case "${1:-}" in
    amd64) version=p6.0 ;;
    arm64) version=p6.0-arm64 ;;
    *) echo "Usage: sh ops/production/prepare.sh amd64|arm64" >&2; exit 2 ;;
esac
arch=$1
fetch() {
    docker pull --platform "linux/$arch" "$1"
    if [ -n "${2:-}" ]; then docker tag "$1" "aet/$2:$version"; fi
}
fetch postgres@sha256:d8b7ec839863b06e7767043b78fe457abac4a467d515669f33db72fa6a232f0d postgres
fetch rustfs/rustfs@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c rustfs
fetch python@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
fetch nginx@sha256:d7651a0bea498cc758e97b83fd83bfd43971169f4a5ef8009ccda1cec48813e7
python3 ops/production/wheels.py "$arch" --cli
npm --prefix web ci --no-audit
docker build --platform "linux/$arch" --network none --provenance=false \
    -f deploy/runner/Dockerfile -t "aet/runner:$version" .
sh deploy/compose/build.sh "$arch"
out=$(mktemp -d)
docker run --rm --pull never --platform "linux/$arch" --network none -v "$out:/output" \
    "aet/app:$version" python -m contracts.export --prefix /aet --out /output
python3 deploy/offline/build.py "$arch" --api "$out"
