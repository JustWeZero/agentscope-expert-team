#!/bin/sh
set -eu
case "${1:-}" in
    amd64) version=p6.0 ;;
    arm64) version=p6.0-arm64 ;;
    *) echo 'usage: sh deploy/compose/build.sh {amd64|arm64}' >&2; exit 2 ;;
esac
npm --prefix web ci --offline --no-audit
npm --prefix web run build -- --base=/aet/
for name in app web; do
    docker build --platform "linux/$1" --network none --provenance=false \
        -f "deploy/compose/$name.Dockerfile" -t "aet/$name:$version" .
done
