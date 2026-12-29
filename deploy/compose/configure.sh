#!/bin/sh
set -eu
umask 077
case "${1:-}" in
    amd64) version=p6.0 ;;
    arm64) version=p6.0-arm64 ;;
    *) echo 'usage: sh configure.sh {amd64|arm64}' >&2; exit 2 ;;
esac
if test -f .env; then
    grep -qx "AET_ARCH=$1" .env || { echo 'architecture mismatch' >&2; exit 1; }
fi
mkdir -p secrets
chmod 700 secrets
for name in postgres identity tasks scheduler jobs runner monitor setup_key master_key sandbox_key worker_key access_key secret_key; do
    file="secrets/$name"
    if ! test -e "$file"; then
        test ! -f .env || { echo "missing $file, restore the original" >&2; exit 1; }
        bytes=32
        if test "$name" = access_key; then bytes=10; fi
        od -An -N "$bytes" -tx1 /dev/urandom | tr -d ' \n' > "$file.tmp"
        test "$(wc -c < "$file.tmp")" -eq "$((bytes * 2))"
        mv "$file.tmp" "$file"
    fi
    test -s "$file"
done
# RustFS runs as UID 10001. Only the two mounted files need to be readable by it.
chmod 444 secrets/access_key secrets/secret_key
test -e secrets/ca.pem || touch secrets/ca.pem
test -e secrets/callbacks || printf '{}' > secrets/callbacks
if ! test -e .env; then
    cat > .env.tmp <<EOF
AET_ARCH=$1
AET_VERSION=$version
AET_PORT=${AET_PORT:-8080}
AET_BIND=127.0.0.1
AET_POOL=$(cat /proc/sys/kernel/random/uuid)
AET_SLOT=$(cat /proc/sys/kernel/random/uuid)
AET_SECOND_POOL=$(cat /proc/sys/kernel/random/uuid)
AET_SECOND_SLOT=$(cat /proc/sys/kernel/random/uuid)
AET_MODEL_TARGETS='[]'
AET_MCP_TARGETS='[]'
TASK_ADMISSION_OPEN=1
AET_SLOW_MS=15000
AET_TRACE=0
EOF
    mv .env.tmp .env
fi
