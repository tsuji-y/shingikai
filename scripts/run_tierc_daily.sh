#!/bin/bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

REPO="/Users/tsujimurayuutakeshi/git/shingikai"
MARKER="$HOME/Library/Logs/shingikai-tierc/daily_marker.log"
PROFILE_DIR="$HOME/Library/Application Support/shingikai-tierc/chrome-profile"

mkdir -p "$HOME/Library/Logs/shingikai-tierc" "$PROFILE_DIR"
cd "$REPO"

# 作業ツリーがクリーンなときのみ最新リモートを取り込む
if [ -z "$(git status --porcelain)" ]; then
  git pull --ff-only || true
fi

"$REPO/.venv/bin/python" "$REPO/mod/tierc_sync.py" \
  --agency all \
  --max-pages 15 \
  --max-pdfs 25 \
  --archive \
  --commit-push \
  --marker-log "$MARKER"
