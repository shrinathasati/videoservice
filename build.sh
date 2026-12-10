#!/usr/bin/env bash
# Render "Build Command":  bash build.sh
set -euo pipefail
cd "$(dirname "$0")"

python -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
# Always pull the newest yt-dlp (YouTube changes often) + the EJS challenge solver.
pip install --upgrade --pre -r requirements.txt

# Build the bgutil PO-token server at the SAME version as the Python plugin.
POT_VER="$(pip show bgutil-ytdlp-pot-provider | awk '/^Version:/{print $2}')"
echo "bgutil plugin version: ${POT_VER}"
rm -rf bgutil-ytdlp-pot-provider
git -c advice.detachedHead=false clone --depth 1 --branch "${POT_VER}" https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git \
  || git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git
cd bgutil-ytdlp-pot-provider/server
npm ci --no-audit --no-fund
npx tsc
echo "Build finished: $(node --version), yt-dlp $(python -m yt_dlp --version)"
