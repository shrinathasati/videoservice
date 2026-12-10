#!/usr/bin/env bash
# Render "Start Command":  bash start.sh
cd "$(dirname "$0")"
source .venv/bin/activate

# Grab the newest yt-dlp on every cold start (free instances restart often), but
# never block startup for long or fail if PyPI is slow.
timeout 60 pip install --quiet --upgrade --pre "yt-dlp[default]" || echo "yt-dlp update skipped"

# One worker (jobs live in memory) with many threads; long timeout for big files.
exec gunicorn app:app \
  --bind "0.0.0.0:${PORT:-10000}" \
  --workers 1 --threads 16 \
  --timeout 300 --graceful-timeout 30 --keep-alive 5
