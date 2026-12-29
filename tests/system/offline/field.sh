#!/bin/sh
# Run from the verified media, with an isolated local engine and a fenced network.
set -eu
umask 077
fail() { echo "$*" >&2; exit 1; }
[ "$#" = 3 ] || fail "Usage: sh field.sh clean|prepare|start|save|restore /absolute/work /absolute/pair"
case "$2:$3" in /*:/*) ;; *) fail "Use absolute paths" ;; esac
unset COMPOSE_PROJECT_NAME COMPOSE_FILE AET_ARCH AET_VERSION
media=$(cd "$(dirname "$0")" && pwd)
cd "$media"
work=$2
pair=$3
site=$work/site-$(cat platform)
target=$work/recovery-$(cat platform)
mkdir -p "$work"
log=$(mktemp -d "$work/$1.XXXXXXXX")
echo "evidence=$log"
date -u > "$log/host"
uname -smr >> "$log/host"
grep -E '^(NAME|VERSION|ID)=' /etc/os-release >> "$log/host"
docker version --format '{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}' >> "$log/host"
docker compose version >> "$log/host"
sha256sum SHA256SUMS >> "$log/host"
docker events --filter type=image --filter event=pull --format '{{.Time}} {{.Action}}' > "$log/pulls" &
watch=$!
trap 'kill "$watch" 2>/dev/null || true' EXIT
start=$(date +%s%3N)
case "$1" in
    clean)
        [ ! -e "$site" ] && [ -z "$(docker ps -aq)" ] && [ -z "$(docker volume ls -q)" ] &&
            [ -z "$(docker images -aq)" ] || fail "Not an empty engine or site"
        grep -qi kylin /etc/os-release || fail "Expected Kylin"
        sh install.sh verify > "$log/check"
        export ENGINE=$(command -v docker)
        cat > "$log/docker" <<'END'
#!/bin/sh
if [ "$1 $2" = "image load" ] && [ "$4" = runner.tar ]; then exit 77; fi
exec "$ENGINE" "$@"
END
        chmod 700 "$log/docker"
        rc=0
        PATH="$log:$PATH" sh install.sh import > "$log/interruption" || rc=$?
        [ "$rc" = 77 ] && [ "$(grep -c '^Imported ' "$log/interruption")" = 2 ] ||
            fail "Expected interruption before package three"
        sh install.sh prepare "$site" > "$log/continued"
        [ "$(grep -c '^Imported ' "$log/continued")" = 3 ] || fail "Missing package"
        ;;
    prepare) sh install.sh prepare "$site" > "$log/prepared" ;;
    start)
        [ -s "$site/.env" ] || fail "Prepare site and provision CA first"
        fingerprint() { (cd "$site" && sha256sum .env secrets/* | sha256sum); }
        prior=$(fingerprint)
        sh install.sh start "$site" > "$log/start"
        sh install.sh start "$site" > "$log/restart"
        [ "$prior" = "$(fingerprint)" ] || fail "Configuration changed"
        (cd "$site" && sh release.sh smoke) > "$log/status"
        ;;
    save) (cd "$site" && sh backup.sh save "$pair") > "$log/save" ;;
    restore)
        sh install.sh import > "$log/import"
        mkdir "$target"
        (cd "$target" && sh "$media/backup.sh" restore "$pair") > "$log/restore"
        cmp "$target/restored.json" "$pair/state.json"
        echo "Restored with admission closed. Check fencing before starting $target"
        ;;
    *) fail "Unknown operation" ;;
esac
echo "elapsed_ms=$(($(date +%s%3N)-start))" > "$log/result"
sleep 1
kill -0 "$watch" || fail "Event collection stopped"
kill "$watch"
wait "$watch" || true
trap - EXIT
echo "pull_events=$(wc -l < "$log/pulls")" >> "$log/result"
cat "$log/result"
[ ! -s "$log/pulls" ] || fail "Unexpected pull"
