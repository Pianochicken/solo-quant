#!/usr/bin/env bash
# Daily PostgreSQL backup script with gzip verification and retention pruning.
#
# Suggested crontab (daily at 03:15 local time):
#   15 3 * * * /path/to/solo-quant/scripts/backup_db.sh >> /path/to/solo-quant/backups/backup.log 2>&1
#
# Restore example:
#   gunzip -c backups/solo_quant_YYYYMMDD_HHMMSS.sql.gz | docker exec -i solo-quant-db psql -U quant_user -d quant_db

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Load .env without clobbering explicitly supplied environment variables
if [[ -f "${ROOT_DIR}/.env" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    if [[ "$line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      key="${BASH_REMATCH[1]}"
      val="${BASH_REMATCH[2]}"
      val="${val%\"}"
      val="${val#\"}"
      val="${val%\'}"
      val="${val#\'}"
      if [[ -z "${!key+x}" ]]; then
        export "${key}=${val}"
      fi
    fi
  done < "${ROOT_DIR}/.env"
fi

CONTAINER_NAME="${POSTGRES_CONTAINER:-solo-quant-db}"
DB_USER="${POSTGRES_USER:-quant_user}"
DB_NAME="${POSTGRES_DB:-quant_db}"
BACKUP_DIR="${BACKUP_DIR:-${ROOT_DIR}/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"

mkdir -p "${BACKUP_DIR}"
TIMESTAMP="$(date -u +%Y%m%d_%H%M%S)"
OUT_FILE="${BACKUP_DIR}/solo_quant_${TIMESTAMP}.sql.gz"
TMP_FILE="${OUT_FILE}.tmp"
trap 'rm -f "${TMP_FILE}"' EXIT

echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Starting pg_dump from ${CONTAINER_NAME} (${DB_NAME})..."
docker exec "${CONTAINER_NAME}" pg_dump -U "${DB_USER}" -d "${DB_NAME}" --clean --if-exists | gzip > "${TMP_FILE}"

gzip -t "${TMP_FILE}"
if [[ ! -s "${TMP_FILE}" ]]; then
  echo "Backup failed: empty dump generated." >&2
  rm -f "${TMP_FILE}"
  exit 1
fi

mv "${TMP_FILE}" "${OUT_FILE}"
SIZE_HUMAN="$(du -h "${OUT_FILE}" | cut -f1)"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Backup verified: ${OUT_FILE} (${SIZE_HUMAN})"

# Prune backups older than retention window
find "${BACKUP_DIR}" -maxdepth 1 -type f -name 'solo_quant_*.sql.gz' -mtime +"${RETENTION_DAYS}" -print -delete
