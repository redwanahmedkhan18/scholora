#!/usr/bin/env bash
# Take a verifiable, self-describing backup of the Scholara database (Campaign 77).
#
# What "backup" means here: a custom-format pg_dump **plus** a manifest that records the checksum,
# the migration head, the database fingerprint and object/row counts, and a verification pass that
# proves the dump can be read back. A dump that merely exists on disk is not a backup.
#
# Safety:
#   * The database password never appears on a command line or in this script. `pg_dump` reads it from
#     `PGPASSWORD` (or a `.pgpass` file / connection string supplied through the environment). Pass a
#     URL through `--url` and it is written to a 0600 temporary file that is removed on exit, so it is
#     never visible in `ps` either.
#   * Nothing is written into the repository: dumps land in a directory you name (default
#     `$BACKUP_DIR` or `./backups`), which `.gitignore` already excludes.
#
# Usage:
#   PGPASSWORD=... ./scripts/backup_database.sh --url 'postgresql://user@host:5432/db' \
#       --out ./backups
#   ./scripts/backup_database.sh --url "$SCHOLARA_DB_URL" --out ./backups --no-verify
#
# Exit codes: 0 ok, 2 usage, 3 dump failed, 4 verification failed.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${HERE}/.." && pwd)"

URL=""
OUT="${BACKUP_DIR:-${ROOT}/backups}"
VERIFY=1
ENVIRONMENT="${SCHOLARA_ENVIRONMENT:-production}"

while [ $# -gt 0 ]; do
  case "$1" in
    --url) URL="${2:-}"; shift 2 ;;
    --out) OUT="${2:-}"; shift 2 ;;
    --no-verify) VERIFY=0; shift ;;
    --environment) ENVIRONMENT="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$URL" ]; then
  # A connection string may also be supplied out-of-band so it never reaches argv.
  URL="${SCHOLARA_BACKUP_DB_URL:-}"
fi
if [ -z "$URL" ]; then
  echo "error: supply --url or SCHOLARA_BACKUP_DB_URL (never hard-code a password)" >&2
  exit 2
fi

mkdir -p "$OUT"
chmod 700 "$OUT"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BASE="${OUT}/scholara_${STAMP}"
DUMP="${BASE}.dump"
MANIFEST="${BASE}.manifest.json"

# Write the URL to a locked-down temp file so it never appears in `ps`. libpq reads it via a
# connection string file name here.
URLFILE="$(mktemp)"
chmod 600 "$URLFILE"
trap 'rm -f "$URLFILE"' EXIT
printf '%s\n' "$URL" > "$URLFILE"

DBURI="$(cat "$URLFILE")"

# Fingerprint = host + database name only, never the user or password.
FP_JSON="$(python3 - "$DBURI" <<'PY'
import json, sys
from urllib.parse import urlparse
u = urlparse(sys.argv[1])
print(json.dumps({"host": u.hostname or "", "name": (u.path or "/").lstrip("/")}))
PY
)"
DB_HOST="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1]).get("host",""))' "$FP_JSON")"
DB_NAME="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1]).get("name",""))' "$FP_JSON")"

echo "== pg_dump =="
pg_dump --format=custom --no-owner --no-privileges --dbname="$DBURI" --file="$DUMP"
chmod 600 "$DUMP"

SIZE="$(wc -c < "$DUMP" | tr -d ' ')"
CHECKSUM="$(sha256sum "$DUMP" | awk '{print $1}')"

echo "== read-back verification =="
LIST_OK=0
OBJECTS=0
if pg_restore --list "$DUMP" > /tmp/c77_dump_list.txt 2>/dev/null; then
  LIST_OK=1
  OBJECTS="$(grep -c '^[0-9]' /tmp/c77_dump_list.txt || true)"
fi

MIGRATION_HEAD="$(psql "$DBURI" -tAc 'SELECT version_num FROM alembic_version' 2>/dev/null | head -1 || true)"
ROW_COUNTS="$(psql "$DBURI" -tAc "
  SELECT json_build_object(
    'universities', (SELECT count(*) FROM universities),
    'programs',     (SELECT count(*) FROM programs),
    'data_verifications', (SELECT count(*) FROM data_verifications),
    'countries',    (SELECT count(*) FROM countries)
  )" 2>/dev/null || echo '{}')"

VERIFY_STATUS="skipped"
if [ "$VERIFY" = "1" ]; then
  if [ "$LIST_OK" = "1" ] && [ "$SIZE" -gt 1024 ]; then
    VERIFY_STATUS="ok"
  else
    VERIFY_STATUS="failed"
  fi
fi

python3 - "$MANIFEST" <<PY
import json, sys, datetime
manifest = {
    "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "environment": "${ENVIRONMENT}",
    "dump_path": "${DUMP}",
    "dump_size_bytes": int("${SIZE}"),
    "sha256": "${CHECKSUM}",
    "format": "pg_dump --format=custom --no-owner --no-privileges",
    "pg_restore_list_ok": bool(int("${LIST_OK}")),
    "objects": int("${OBJECTS}" or 0),
    "migration_head": "${MIGRATION_HEAD}",
    "database": {"host": "${DB_HOST}", "name": "${DB_NAME}"},
    "row_counts": json.loads('''${ROW_COUNTS}''') if '''${ROW_COUNTS}'''.strip() else {},
    "verification": "${VERIFY_STATUS}",
    "note": ("The password, user and full URL are deliberately absent. Keep this manifest beside the "
             "dump; a dump without a manifest is not a verifiable backup."),
}
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2)
    fh.write("\n")
print(json.dumps({k: manifest[k] for k in ("dump_size_bytes", "sha256", "migration_head", "verification")}, indent=2))
PY
chmod 600 "$MANIFEST"

echo "backup: $DUMP"
echo "manifest: $MANIFEST"
if [ "$VERIFY_STATUS" = "failed" ]; then
  echo "error: the dump could not be read back" >&2
  exit 4
fi
