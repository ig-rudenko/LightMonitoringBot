#!/usr/bin/env bash
set -euo pipefail
umask 077

source_db=${1:-/data/power-monitor.db}
backup_dir=${BACKUP_DIR:-./backups}
retention=${BACKUP_RETENTION_DAYS:-14}
mode=${BACKUP_SOURCE:-local}

if [[ ! $retention =~ ^[1-9][0-9]*$ ]]; then
    printf 'BACKUP_RETENTION_DAYS должен быть целым положительным числом.\n' >&2
    exit 2
fi

case "$mode" in
    local) reader=("${BACKUP_PYTHON:-python3}") ;;
    compose) reader=(docker compose exec -T power-monitor python) ;;
    *) printf 'BACKUP_SOURCE должен быть local или compose.\n' >&2; exit 2 ;;
esac

mkdir -p -- "$backup_dir"
scratch=$(mktemp -d "$backup_dir/.power-monitor.XXXXXXXX")
trap 'rm -f -- "$scratch/archive.gz" "$scratch/archive.sha256"; rmdir -- "$scratch"' EXIT
name="power-monitor-$(date -u +'%Y%m%dT%H%M%S%N')Z.db.gz"

"${reader[@]}" - "$source_db" <<'PY' | gzip -c > "$scratch/archive.gz"
from contextlib import closing
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
import sqlite3
import sys

source = Path(sys.argv[1]).resolve().as_uri() + "?mode=ro"
with TemporaryDirectory() as work:
    snapshot = Path(work) / "snapshot.sqlite"
    with closing(sqlite3.connect(source, uri=True, timeout=5)) as live:
        with closing(sqlite3.connect(snapshot)) as backup:
            live.backup(backup, pages=128, sleep=0.05)
            # Архив содержит самостоятельный файл без сопутствующего WAL.
            if backup.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise RuntimeError("Не удалось отключить WAL в копии базы")
            if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Проверка целостности резервной копии не пройдена")
    with snapshot.open("rb") as stream:
        copyfileobj(stream, sys.stdout.buffer)
PY

gzip -t -- "$scratch/archive.gz"
hash=$(sha256sum -- "$scratch/archive.gz")
printf '%s  %s\n' "${hash%% *}" "$name" > "$scratch/archive.sha256"
mv -- "$scratch/archive.gz" "$backup_dir/$name"
mv -- "$scratch/archive.sha256" "$backup_dir/$name.sha256"
find "$backup_dir" -maxdepth 1 -type f \
    \( -name 'power-monitor-*.db.gz' -o -name 'power-monitor-*.db.gz.sha256' \) \
    -mmin "+$((retention * 1440 - 1))" -delete
printf 'Резервная копия сохранена: %s\n' "$backup_dir/$name"
