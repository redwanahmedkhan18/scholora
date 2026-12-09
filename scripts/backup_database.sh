#!/usr/bin/env bash
# Take a verifiable, self-describing backup of the Scholara database (Campaign 77, hardened C79).
#
# What "backup" means here: a custom-format pg_dump **plus** a manifest that records the checksum,
# the migration head, the database fingerprint and object/row counts, and a verification pass that
# proves the dump can be read back. A dump that merely exists on disk is not a backup.
#
# Safety and correctness:
#   * Driver suffixes are normalised for the CLI tools. Production sets a SQLAlchemy URL such as
#     `postgresql+psycopg://...`; `pg_dump`/`psql` refuse that scheme (they fall back to a local
#     socket and fail). This script strips `+driver` and maps `postgres://` -> `postgresql://`
#     before calling the tools, so it can actually back up the database the app connects to.
#   * The connection string is passed to `pg_dump` through `PGDATABASE`, not argv, so it is not
#     visible in `ps`. The password is expected in `PGPASSWORD` (or a `.pgpass` file); it is never
#     echoed by this script.
#   * The URL is written to a 0600 temp file that is removed on exit. Nothing is written into the
#     repository: dumps land in a directory you name (default `$BACKUP_DIR` or `./backups`), which
#     `.gitignore` excludes.
#
# Usage:
#   PGPASSWORD=... ./scripts/backup_database.sh --url 'postgresql+psycopg://user@host:5432/db' --out ./backups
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
    -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$URL" ]; then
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

SCRATCH="$(mktemp -d)"
chmod 700 "$SCRATCH"
# Only the scratch directory is removed on exit; a partial dump stays on disk so it can be examined.
trap 'rm -rf "$SCRATCH"' EXIT

# Normalise the SQLAlchemy URL into individual libpq environment variables, so the connection string
# (and any password) never appears in argv, and so the driver suffix that libpq rejects is dropped.
URLFILE="${SCRATCH}/url"
printf '%s\n' "$URL" > "$URLFILE"
chmod 600 "$URLFILE"
ENVFILE="${SCRATCH}/libpq_env.sh"

FP_JSON="$(python3 - "$URLFILE" "$ENVFILE" "${PGPASSWORD:+set}" <<'PY'
import json, os, shlex, sys
from urllib.parse import urlparse, parse_qs, unquote

src = open(sys.argv[1], encoding="utf-8").read().strip()
u = urlparse(src)
lines = []

def put(k, v):
    if v not in (None, ""):
        lines.append(f"export {k}={shlex.quote(str(v))}")

put("PGHOST", u.hostname)
put("PGPORT", u.port)
put("PGUSER", unquote(u.username) if u.username else None)
put("PGDATABASE", (u.path or "/").lstrip("/"))

qs = parse_qs(u.query or "")
if "sslmode" in qs:
    put("PGSSLMODE", qs["sslmode"][0])
if "sslrootcert" in qs:
    put("PGSSLROOTCERT", qs["sslrootcert"][0])

# Only forward a URL password when the caller did not already provide PGPASSWORD.
if u.password and sys.argv[3] != "set":
    put("PGPASSWORD", unquote(u.password))

with open(sys.argv[2], "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + ("\n" if lines else ""))
os.chmod(sys.argv[2], 0o600)

print(json.dumps({"host": u.hostname or "", "name": (u.path or "/").lstrip("/"),
                  "scheme_in": u.scheme}))
PY
)"
DB_HOST="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1]).get("host",""))' "$FP_JSON")"
DB_NAME="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1]).get("name",""))' "$FP_JSON")"
SCHEME_IN="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1]).get("scheme_in",""))' "$FP_JSON")"

set -a
. "$ENVFILE"
set +a

echo "== pg_dump =="
pg_dump --format=custom --no-owner --no-privileges --file="$DUMP"
chmod 600 "$DUMP"

SIZE="$(wc -c < "$DUMP" | tr -d ' ')"
CHECKSUM="$(sha256sum "$DUMP" | awk '{print $1}')"

echo "== read-back verification =="
LIST_OK=0
OBJECTS=0
if pg_restore --list "$DUMP" > "${SCRATCH}/list.txt" 2>/dev/null; then
  LIST_OK=1
  OBJECTS="$(grep -c '^[0-9]' "${SCRATCH}/list.txt" || true)"
fi

# Metadata queries fail soft (a restored-from-nothing database may lack a table); never shell-embed
# the raw output into Python - write it to files and let Python read them, so an unexpected newline,
# quote or error string cannot corrupt the manifest.
psql -tAc 'SELECT version_num FROM alembic_version' > "${SCRATCH}/migration_head" 2>/dev/null || true
psql -tAc "
  SELECT json_build_object(
    'universities', (SELECT count(*) FROM universities),
    'programs',     (SELECT count(*) FROM programs),
    'data_verifications', (SELECT count(*) FROM data_verifications),
    'countries',    (SELECT count(*) FROM countries)
  )" > "${SCRATCH}/row_counts.json" 2>/dev/null || true

VERIFY_STATUS="skipped"
if [ "$VERIFY" = "1" ]; then
  if [ "$LIST_OK" = "1" ] && [ "$SIZE" -gt 1024 ]; then
    VERIFY_STATUS="ok"
  else
    VERIFY_STATUS="failed"
  fi
fi

python3 - "$MANIFEST" "$SCRATCH" "$DUMP" "$SIZE" "$CHECKSUM" "$LIST_OK" "$OBJECTS" \
         "$ENVIRONMENT" "$VERIFY_STATUS" "$DB_HOST" "$DB_NAME" "$SCHEME_IN" <<'PY'
import json, os, sys, datetime

manifest_path, scratch, dump, size, checksum, list_ok, objects, env, verify, host, name, scheme_in = sys.argv[1:14]

def _read(p):
    try:
        with open(p, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""

migration_head = _read(os.path.join(scratch, "migration_head"))
raw_counts = _read(os.path.join(scratch, "row_counts.json"))
try:
    row_counts = json.loads(raw_counts) if raw_counts else {}
except json.JSONDecodeError:
    row_counts = {"_unparsed": raw_counts[:200]}

manifest = {
    "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "environment": env,
    "dump_path": dump,
    "dump_size_bytes": int(size),
    "sha256": checksum,
    "format": "pg_dump --format=custom --no-owner --no-privileges",
    "pg_restore_list_ok": bool(int(list_ok)),
    "objects": int(objects or 0),
    "migration_head": migration_head,
    "database": {"host": host, "name": name},
    "scheme_normalised_from": scheme_in,
    "row_counts": row_counts,
    "verification": verify,
    "note": ("The password, user and full URL are deliberately absent. Keep this manifest beside the "
             "dump; a dump without a manifest is not a verifiable backup."),
}
with open(manifest_path, "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2)
    fh.write("\n")
print(json.dumps({k: manifest[k] for k in ("dump_size_bytes", "sha256", "migration_head", "verification", "row_counts")}, indent=2))
PY
chmod 600 "$MANIFEST"

echo "backup: $DUMP"
echo "manifest: $MANIFEST"
if [ "$VERIFY_STATUS" = "failed" ]; then
  echo "error: the dump could not be read back" >&2
  exit 4
fi
