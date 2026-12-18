#!/usr/bin/env bash
# Publish a validated local snapshot to the benchmark service on cpu75.
set -euo pipefail
base=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
release_id=$(date -u +%Y%m%dT%H%M%SZ)-$$
prefix=/opt/polymer-benchmark-board
remote="$prefix/releases/$release_id"
ssh_opts=(-o BatchMode=yes -o UpdateHostKeys=no)
keep_snapshot=false
if [[ ${1:-} == --keep-live-snapshot ]]; then
    keep_snapshot=true
    shift
fi
[[ $# == 0 ]] || { echo 'Usage: deploy/publish.sh [--keep-live-snapshot]' >&2; exit 2; }
for file in index.html styles.css app.js rich.js api-guide.html vendor/katex/katex.min.js vendor/katex/mhchem.min.js vendor/katex/katex.min.css vendor/markdown-it/markdown-it.min.js vendor/katex/fonts/KaTeX_Main-Regular.woff2; do
    test -s "$base/web/$file"
done
if ! $keep_snapshot; then
    test -s "$base/release/board.sqlite"
    digest=$(python3 - "$base/release/board.sqlite" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], 'rb') as f:
    for block in iter(lambda: f.read(4*1024*1024), b''):
        h.update(block)
print(h.hexdigest())
PY
)
else
    digest=keep
fi
ssh "${ssh_opts[@]}" CPU75 bash -s -- "$remote" <<'SH'
set -eu
test "$(hostname -s)" = cpu75
ip -4 addr show | grep -q 'inet 172\.16\.12\.75/'
test ! -e "$1"
install -d -m 0755 "$1" "$1/release" "$1/web" "$1/data" "$1/data/provenance"
SH
rsync -a -e 'ssh -o BatchMode=yes -o UpdateHostKeys=no' "$base/server.py" "$base/agent_api.py" "$base/standard_api.py" "$base/openapi.json" "$base/deploy/bench-atlas-preview.service" "CPU75:$remote/"
rsync -a -e 'ssh -o BatchMode=yes -o UpdateHostKeys=no' "$base/web/" "CPU75:$remote/web/"
if ! $keep_snapshot; then
    rsync -a -e 'ssh -o BatchMode=yes -o UpdateHostKeys=no' --include='*.json' --exclude='*' "$base/data/provenance/" "CPU75:$remote/data/provenance/"
    rsync -az -e 'ssh -o BatchMode=yes -o UpdateHostKeys=no' "$base/release/board.sqlite" "CPU75:$remote/release/"
fi
ssh "${ssh_opts[@]}" CPU75 bash -s -- "$remote" "$digest" <<'SH'
set -euo pipefail
prefix=/opt/polymer-benchmark-board
new=$1
[[ $new == "$prefix/releases/"* && $(readlink -f -- "$new") == "$new" ]]
exec 9>"$prefix/publish.lock"
flock -x 9
unit=bench-atlas-preview.service
unit_path=/etc/systemd/system/$unit
live=$(systemctl show -p WorkingDirectory --value "$unit")
if [[ $2 == keep ]]; then
    test -s "$live/release/board.sqlite"
    cp --reflink=auto "$live/release/board.sqlite" "$new/release/board.sqlite"
    cp -a "$live/data/provenance/." "$new/data/provenance/"
    cmp "$live/release/board.sqlite" "$new/release/board.sqlite"
else
    printf '%s  %s\n' "$2" "$new/release/board.sqlite" | sha256sum -c -
fi
chmod 0755 "$new" "$new/web" "$new/release"
chmod 0644 "$new/server.py" "$new/agent_api.py" "$new/standard_api.py" "$new/openapi.json" "$new/release/board.sqlite"
chmod -R a+rX "$new/web" "$new/data"
if [[ ! -f "$prefix/upload.env" ]]; then
    install -m 0600 "$live/upload.env" "$prefix/upload.env"
fi
test -s "$prefix/upload.env"
cp -p "$unit_path" "$new/previous.service"
previous=$(readlink -f -- "$prefix/current" || true)
# Atomic replacement of this application's symlink only.
python3 - "$prefix" "$new" <<'PY'
import os, sys
from pathlib import Path
base, new = map(Path, sys.argv[1:])
current = base/'current'
if current.exists() and not current.is_symlink():
    raise RuntimeError('Unexpected current path')
tmp = base/('link-' + new.name)
tmp.symlink_to(new)
os.replace(tmp, current)
PY
install -m 0644 "$new/$unit" "$unit_path"
systemctl daemon-reload
url=http://172.16.12.75:18176
if systemctl restart "$unit" && curl --noproxy '*' -fsS --retry 30 --retry-delay 1 --retry-connrefused "$url/api/overview" -o /dev/null && curl --noproxy '*' -fsS "$url/" | grep -F 'href="#view=models"' >/dev/null && curl --noproxy '*' -fsS "$url/api/v1/evaluations?dataset=polyie&limit=1" -o /dev/null && curl --noproxy '*' -fsS "$url/api-guide" -o /dev/null && curl --noproxy '*' -fsS "$url/api/v1/openapi.json" -o /dev/null; then
    systemctl is-active "$unit"
    systemctl enable "$unit"
    systemctl disable --now polymer-benchmark-board.service polymer-benchmark-campus.service polymer-benchmark-campus.socket
    printf 'Published %s\n' "$new"
else
    install -m 0644 "$new/previous.service" "$unit_path"
    if [[ $previous == "$prefix/releases/"* && -d $previous ]]; then
        python3 - "$prefix" "$previous" <<'PY'
import os, sys
from pathlib import Path
base, previous = map(Path, sys.argv[1:])
tmp = base/('rollback-' + str(os.getpid()))
tmp.symlink_to(previous)
os.replace(tmp, base/'current')
PY
    fi
    systemctl daemon-reload
    systemctl reset-failed "$unit"
    systemctl restart "$unit"
    exit 1
fi
SH
