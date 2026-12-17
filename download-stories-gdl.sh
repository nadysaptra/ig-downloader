#!/bin/bash
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for envf in "$SCRIPT_DIR/../.env" "$SCRIPT_DIR/.env"; do [ -f "$envf" ] && { set -a; source "$envf"; set +a; }; done
GALLERY_DL="gallery-dl"; [ -f "$SCRIPT_DIR/venv/bin/gallery-dl" ] && GALLERY_DL="$SCRIPT_DIR/venv/bin/gallery-dl"
COOKIE_FILE="$SCRIPT_DIR/cookies.txt"; [ -f "$SCRIPT_DIR/config/cookies.txt" ] && COOKIE_FILE="$SCRIPT_DIR/config/cookies.txt"
DOWNLOAD_DIR="$SCRIPT_DIR/downloads"
TARGETS_FILE="$SCRIPT_DIR/targets.txt"
ARCHIVE_FILE="$SCRIPT_DIR/archive.sqlite"
if [ -n "${LOCAL_GATEWAY:-}" ] && curl -s --connect-timeout 2 "http://${LOCAL_GATEWAY}" -o /dev/null 2>/dev/null; then export HTTP_PROXY="http://${PROXY_USER}:${PROXY_PASS}@${LOCAL_GATEWAY}" HTTPS_PROXY="http://${PROXY_USER}:${PROXY_PASS}@${LOCAL_GATEWAY}"; fi
while IFS= read -r TARGET || [[ -n "$TARGET" ]]; do
  TARGET=$(echo "$TARGET" | xargs)
  [[ -z "$TARGET" || "$TARGET" =~ ^# ]] && continue
  CLEAN="${TARGET#https://}"; CLEAN="${CLEAN#http://}"; CLEAN="${CLEAN#www.}"; CLEAN="${CLEAN%%\?*}"; CLEAN="${CLEAN#/}"
  if [[ "$CLEAN" == instagram.com/stories/* ]]; then URL="https://www.${CLEAN%/}/"; else U="${CLEAN#@}"; U="${U%%/*}"; URL="https://www.instagram.com/stories/${U}/"; fi
  "$GALLERY_DL" --cookies "$COOKIE_FILE" --download-archive "$ARCHIVE_FILE" -d "$DOWNLOAD_DIR" -o "extractor.instagram.stories=true" "$URL"
  sleep $((60 + RANDOM % 60))
done < "$TARGETS_FILE"
