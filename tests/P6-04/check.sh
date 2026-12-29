#!/bin/sh
# Exercise the installer on a real media directory. Never address the host daemon.
set -eu
media=$(cd "$1" && pwd)
arch=$(cat "$media/platform")
sh "$media/install.sh" verify "$arch"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
mkdir "$scratch/bin" "$scratch/state" "$scratch/engine"
export PATH="$scratch/bin:$PATH" P6_ENGINE="$scratch/engine" P6_ARCH="$arch"
cp -r "$media" "$scratch/copy"
cd "$scratch/copy"
printf 'existing\n' > "$scratch/state/sentinel"
cat > "$scratch/bin/uname" <<'END'
#!/bin/sh
case "$P6_ARCH" in amd64) echo x86_64 ;; arm64) echo aarch64 ;; esac
END
cat > "$scratch/bin/docker" <<'END'
#!/bin/sh
set -eu
echo "$*" >> "$P6_ENGINE/commands"
case "$1 $2" in
    'version --format') echo "linux/$P6_ARCH" ;;
    'compose version') echo "compose test" ;;
    'image inspect')
        for ref do :; done
        name=${ref%:*}
        cat "$P6_ENGINE/${name#aet/}" 2>/dev/null ;;
    'image load')
        name=${4%.tar}
        if [ "$name" = "${STOP_AT:-}" ]; then exit 17; fi
        awk -v name="$name" '$1 == name {print $3}' images.tsv > "$P6_ENGINE/$name"
        echo "$name" >> "$P6_ENGINE/loads" ;;
    *) exit 19 ;;
esac
END
chmod +x "$scratch/bin/docker" "$scratch/bin/uname"
reject() {
    if sh install.sh prepare "$scratch/state" > "$scratch/error" 2>&1; then exit 1; fi
    [ ! -e "$P6_ENGINE/commands" ]
    [ "$(ls -A "$scratch/state")" = sentinel ]
    [ "$(cat "$scratch/state/sentinel")" = existing ]
    echo "$arch $1 rejected before Docker and state changes"
}
mv runner.tar runner.missing
reject missing
mv runner.missing runner.tar
case "$arch" in amd64) P6_ARCH=arm64 ;; arm64) P6_ARCH=amd64 ;; esac
reject architecture
P6_ARCH=$arch
mv web.tar web.good
cp web.good web.tar
printf 'X' | dd of=web.tar bs=1 seek=17 conv=notrunc 2>/dev/null
if cmp -s web.good web.tar; then printf 'Y' | dd of=web.tar bs=1 seek=17 conv=notrunc 2>/dev/null; fi
reject checksum
mv web.good web.tar
mv configure.sh config.good
reject dependency
mv config.good configure.sh
if STOP_AT=runner sh install.sh prepare "$scratch/state" > "$scratch/log"; then exit 1; else [ "$?" = 17 ]; fi
[ "$(wc -l < "$P6_ENGINE/loads")" -eq 2 ]
[ "$(ls -A "$scratch/state")" = sentinel ]
sh install.sh prepare "$scratch/state" >> "$scratch/log"
(cd "$scratch/state" && sha256sum .env secrets/*) > "$scratch/before"
sh install.sh prepare "$scratch/state" >> "$scratch/log"
(cd "$scratch/state" && sha256sum --check --quiet "$scratch/before")
[ "$(paste -sd ' ' "$P6_ENGINE/loads")" = 'postgres rustfs runner app web' ]
if grep -q 'pull' "$P6_ENGINE/commands"; then exit 1; fi
echo "$arch simulated resume: 2 + 3 + 0 imported, 0 missing, 0 pull, stable credentials"
