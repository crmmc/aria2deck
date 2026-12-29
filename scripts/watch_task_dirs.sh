#!/usr/bin/env bash

set -u

TASK_ID="${1:-}"
if [[ -n "$TASK_ID" ]]; then
  OUTPUT_FILE="${2:-./task-${TASK_ID}-watch.log}"
  BASE_DIR="${3:-/Downloads/aria2deck}"
else
  OUTPUT_FILE="${2:-./task-watch.log}"
  BASE_DIR="${1:-/Downloads/aria2deck}"
fi

OBJECTS_DIR="${BASE_DIR}/objects"
INGEST_DIR="${BASE_DIR}/.ingest"
PACKS_DIR="${BASE_DIR}/packs"

echo "[watch] task_id=${TASK_ID:-ALL}" | tee -a "$OUTPUT_FILE"
echo "[watch] base_dir=${BASE_DIR}" | tee -a "$OUTPUT_FILE"
echo "[watch] objects_dir=${OBJECTS_DIR}" | tee -a "$OUTPUT_FILE"
echo "[watch] ingest_dir=${INGEST_DIR}" | tee -a "$OUTPUT_FILE"
echo "[watch] packs_dir=${PACKS_DIR}" | tee -a "$OUTPUT_FILE"
echo "[watch] interval=1s" | tee -a "$OUTPUT_FILE"
echo "[watch] start_time=$(date '+%F %T %z')" | tee -a "$OUTPUT_FILE"

while true; do
  {
    echo ""
    echo "===== $(date '+%F %T %z') ====="

    echo "[dir] ${BASE_DIR}"
    ls -lah "${BASE_DIR}" 2>&1

    if [[ -n "$TASK_ID" ]]; then
      echo "[task-dir] ${BASE_DIR}/${TASK_ID}"
      ls -lah "${BASE_DIR}/${TASK_ID}" 2>&1
    else
      for dir in "$BASE_DIR"/*; do
        [[ -d "$dir" ]] || continue
        name="${dir##*/}"
        [[ "$name" =~ ^[0-9]+$ ]] || continue
        echo "[task-dir] ${dir}"
        ls -lah "$dir" 2>&1
      done
    fi

    for dir in "$OBJECTS_DIR" "$INGEST_DIR" "$PACKS_DIR"; do
      echo "[dir] ${dir}"
      ls -lah "$dir" 2>&1
    done
  } >> "$OUTPUT_FILE"

  sleep 1
done
