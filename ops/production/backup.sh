#!/bin/sh
# Run inside the installation directory. The operator must fence other writers.
set -eu
umask 077
fail() { echo "$*" >&2; exit 1; }
dc() { docker compose --profile secondary -f compose.yaml "$@"; }
once() { dc run --rm --no-deps --pull never -T --user 0:0 --entrypoint sh "$@"; }
inventory() { dc run --rm --no-deps --pull never -T init python -m ops.production.snapshot; }
data_up() { dc up -d --no-build --pull never --wait --wait-timeout 120 postgres rustfs; }
images() {
    version=$(sed -n 's/^AET_VERSION=//p' .env | tr -d '\r')
    arch=$(sed -n 's/^AET_ARCH=//p' .env | tr -d '\r')
    test "$(docker version --format '{{.Server.Arch}}')" = "$arch" || fail "Architecture mismatch"
    for service in postgres rustfs app runner web; do
        docker image inspect --platform "linux/$arch" --format '{{.Id}}' "aet/$service:$version"
    done
}
verify() {
    test -f "$dir/COMPLETE" || fail "Incomplete pair"
    (cd "$dir" && sha256sum -c COMPLETE && sha256sum -c SHA256SUMS)
}
test "$#" = 2 || fail "Usage: sh backup.sh save|check|restore /absolute/snapshot"
dir=$2
case "$dir" in /*) ;; *) fail "Use an absolute snapshot path" ;; esac
case "$1" in
    save)
        test -f compose.yaml && test -s .env && test -s secrets/master_key || fail "Missing installation"
        mkdir -m 700 "$dir"
        images > "$dir/images"
        # No published snapshot until both stores, configuration and inventories agree.
        sh release.sh drain
        dc stop web worker-secondary worker scheduler api
        data_up
        inventory > "$dir/state.json"
        dc stop postgres rustfs
        once postgres -c 'tar -C "$PGDATA" -cpf - .' > "$dir/postgres.tar"
        once rustfs -c 'tar -C /data -cpf - .' > "$dir/objects.tar"
        tar -cpf "$dir/setup.tar" .env secrets compose.yaml configure.sh backup.sh release.sh
        (cd "$dir" && sha256sum images state.json postgres.tar objects.tar setup.tar > SHA256SUMS &&
            sha256sum SHA256SUMS > COMPLETE.tmp && mv COMPLETE.tmp COMPLETE)
        echo "Pair saved. Keep the original installation stopped until cutover or restart."
        ;;
    check) verify ;;
    restore)
        verify
        test -z "$(ls -A)" || fail "Restore only inside a new empty directory"
        tar -xpf "$dir/setup.tar"
        images > restored.images
        cmp "$dir/images" restored.images || fail "Image mismatch"
        test -z "$(dc ps --all -q)" || fail "Use a new Compose project"
        project=$(dc config | awk '/^name: / {print $2}')
        test -n "$project" || fail "Unknown Compose project"
        for volume in pgdata objects; do
            if docker volume inspect "${project}_$volume" >/dev/null 2>&1; then
                fail "Select a project without existing data volumes"
            fi
        done
        once postgres -c 'test -z "$(ls -A "$PGDATA")"' || fail "Database already present"
        once rustfs -c 'test -z "$(ls -A /data | grep -vxF .rustfs)" && test ! -s /data/.rustfs/format.json' ||
            fail "Object store already present"
        once postgres -c 'tar -C "$PGDATA" -xpf -' < "$dir/postgres.tar"
        once rustfs -c 'tar -C /data -xpf -' < "$dir/objects.tar"
        data_up
        inventory > restored.json
        cmp "$dir/state.json" restored.json || fail "Restored rows or objects differ"
        echo "Pair verified. Application services remain stopped."
        ;;
    *) fail "Expected save, check or restore" ;;
esac
