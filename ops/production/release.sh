#!/bin/sh
set -eu
umask 077
unset AET_VERSION AET_ARCH
dc() { docker compose --profile secondary -f compose.yaml "$@"; }
fail() { echo "$*" >&2; exit 1; }
setting() { sed -n "s/^$1=//p" .env | tr -d '\r'; }
sql() { dc exec -T postgres psql -XqAt -v ON_ERROR_STOP=1 -U aet -d aet -c "$1"; }
status() {
    sql "SELECT json_build_object('accepting', accepting,
      'leases',(SELECT count(*) FROM active_leases),
      'queued',(SELECT count(*) FROM task WHERE state='ready'),
      'expired',(SELECT count(*) FROM task WHERE state='running' AND due<=now()),
      'jobs',(SELECT tracking FROM deployment_activity),
      'exceptions',(SELECT job_errors FROM deployment_activity),
      'waiting',(SELECT waiting FROM deployment_activity),
      'unknown',(SELECT unknown FROM deployment_activity))
      FROM deployment_admission"
}
drain() {
    start=$(date +%s)
    sql "SET lock_timeout='5s'; UPDATE deployment_admission SET accepting=false WHERE accepting"
    while :; do
        active=$(sql "SELECT count(*) FROM active_leases")
        elapsed=$(($(date +%s) - start))
        if [ "$elapsed" -gt 150 ]; then
            status
            echo "Drain exceeded 150 seconds. Admission remains closed." >&2
            exit 1
        fi
        [ "$active" != 0 ] || break
        sleep 1
    done
    status
    echo "drain_seconds=$elapsed grace_seconds=150"
}
pools_ready() {
    [ "$(sql "SELECT EXISTS(SELECT FROM deployment_slots) AND NOT EXISTS
        (SELECT FROM deployment_queue WHERE enabled AND NOT compatible)")" = t ]
}
smoke() {
    dc exec -T web curl -fsS --max-time 5 http://127.0.0.1:8080/aet/healthz
    expected=503
    if [ "$(sql 'SELECT accepting FROM deployment_admission')" = t ]; then expected=200; fi
    code=$(dc exec -T web curl -sS -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8080/aet/readyz)
    echo " readyz=$code"
    [ "$code" = "$expected" ] || fail "Unexpected readiness"
    pools_ready || fail "Pool not ready"
    status
}
switch_release() {
    current=$(setting AET_VERSION)
    arch=$(setting AET_ARCH)
    target=$1
    for version in "$target" "$current"; do
        case "$version" in ''|[.-]*|*[!a-zA-Z0-9_.-]*) fail "Invalid version" ;; esac
    done
    [ "$(docker version --format '{{.Server.Arch}}')" = "$arch" ] || fail "Incorrect platform"
    for name in postgres rustfs runner app web; do
        candidate=$(docker image inspect --platform "linux/$arch" -f '{{.Id}}' "aet/$name:$target")
        case "$name" in
            postgres|rustfs)
                [ "$candidate" = "$(docker inspect -f '{{.ImageManifestDescriptor.Digest}}' "$(dc ps -q "$name")")" ] ||
                    fail "Data service changed. Use paired restore." ;;
        esac
    done
    if [ ! -f .release-previous ]; then
        [ "$current" != "$target" ] || fail "Already installed"
        secondary=$(dc ps --all -q worker-secondary)
        printf '%s\n%s\n%s\n' "$current" "$target" "${secondary:+worker-secondary}" > .release.tmp
        mv .release.tmp .release-previous
    fi
    prior=$(sed -n 1p .release-previous)
    next=$(sed -n 2p .release-previous)
    secondary=$(sed -n 3p .release-previous)
    case "$secondary" in ''|worker-secondary) ;; *) fail "Invalid secondary" ;; esac
    [ "$target" = "$prior" ] || [ "$target" = "$next" ] || fail "Resolve pending release first"
    drain
    echo "$target" > .release-changing
    # Fence both claim loops before replacing their common scheduler. A reply or
    # callback during the drain may have put a continuation back on the queue.
    stopped=$(date +%s)
    dc stop worker $secondary
    stop_seconds=$(($(date +%s) - stopped))
    echo "worker_stop_seconds=$stop_seconds grace_seconds=150"
    [ "$stop_seconds" -le 150 ] || fail "Worker stop exceeded grace"
    [ "$(sql 'SELECT count(*) FROM active_leases')" = 0 ] || fail "Worker lease remains"
    sed "s/^AET_VERSION=.*/AET_VERSION=$target/" .env > .env.tmp
    mv .env.tmp .env
    for service in scheduler worker $secondary api web; do
        start=$(date +%s)
        dc up --no-deps --wait --wait-timeout 120 -d --pull never --no-build "$service"
        elapsed=$(($(date +%s) - start))
        echo "service=$service elapsed_seconds=$elapsed"
        [ "$elapsed" -le 150 ] || fail "Service replacement exceeded grace"
    done
    deadline=$(($(date +%s)+30))
    until pools_ready; do
        [ "$(date +%s)" -lt "$deadline" ] || fail "Pool not ready after replacement"
        sleep 1
    done
    smoke
    mv .release-changing .release-verified
    if [ "$prior" = "$target" ]; then mv .release-previous .release-rolled-back; fi
    echo "Release $target verified. Run resume after checking the business records."
}
case "${1:-}" in
    drain) drain ;;
    resume)
        [ ! -e .release-changing ] || fail "Complete or roll back the interrupted release first"
        pools_ready || fail "Cannot resume with unavailable pools"
        sql "UPDATE deployment_admission SET accepting=true WHERE NOT accepting"
        if ! sh "$0" smoke; then
            sql "UPDATE deployment_admission SET accepting=false"
            fail "Readiness failed. Admission closed."
        fi ;;
    smoke) smoke ;;
    roll) switch_release "${2:-}" ;;
    rollback) switch_release "$(sed -n 1p .release-previous)" ;;
    finalize)
        [ ! -e .release-changing ] && [ "$(sql 'SELECT accepting FROM deployment_admission')" = t ] ||
            fail "Complete and resume the release first"
        smoke
        mv .release-previous .release-finalized ;;
    status) status ;;
    *) echo 'Usage: sh release.sh drain|resume|status|smoke|roll VERSION|rollback|finalize' >&2; exit 2 ;;
esac
