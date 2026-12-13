#!/usr/bin/env bash
# One-command setup for an Oracle Cloud "Always Free" Ubuntu server.
#
# Usage (on the server, as the default "ubuntu" user):
#   bash oracle_setup.sh
#
# Re-running it is safe: it updates the code and restarts the app.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/shrinathasati/videoservice.git}"
APP_DIR="/opt/videoservice"
APP_PORT=8000
RUN_USER="$(whoami)"

echo "==> 1/7 Installing system packages"
sudo apt-get update -y
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
  python3 python3-venv python3-pip ffmpeg git curl ca-certificates gnupg \
  debian-keyring debian-archive-keyring apt-transport-https iptables-persistent

echo "==> 2/7 Installing Node.js 22"
if ! command -v node >/dev/null || [[ "$(node -v)" != v22* ]]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi

echo "==> 3/7 Installing Caddy (web server with automatic free HTTPS)"
if ! command -v caddy >/dev/null; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -y && sudo apt-get install -y caddy
fi

echo "==> 4/7 Getting the app code"
sudo mkdir -p "$APP_DIR" && sudo chown "$RUN_USER":"$RUN_USER" "$APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" pull --ff-only
else
  git clone "$REPO_URL" "$APP_DIR"
fi
cd "$APP_DIR"
bash build.sh

echo "==> 5/7 Settings"
if [ ! -f "$APP_DIR/.env" ]; then
  read -rp "Paste your proxy URL(s) (comma-separated, or leave empty): " PROXY
  cat > "$APP_DIR/.env" <<EOF
PORT=$APP_PORT
PROXY_URLS=$PROXY
MAX_CONCURRENT_DOWNLOADS=4
MAX_HEIGHT=1080
CACHE_MINUTES=15
EOF
  chmod 600 "$APP_DIR/.env"
fi
[ -f "$APP_DIR/cookies.txt" ] || echo "   NOTE: no cookies.txt yet - upload it to $APP_DIR/cookies.txt (see guide)."

echo "==> 6/7 Creating the background service"
sudo tee /etc/systemd/system/videoservice.service >/dev/null <<EOF
[Unit]
Description=YouTube downloader (videoservice)
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=/bin/bash $APP_DIR/start.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
# Daily restart at 04:00 so start.sh pulls the newest yt-dlp.
sudo tee /etc/systemd/system/videoservice-restart.service >/dev/null <<EOF
[Unit]
Description=Restart videoservice to update yt-dlp
[Service]
Type=oneshot
ExecStart=/bin/systemctl restart videoservice
EOF
sudo tee /etc/systemd/system/videoservice-restart.timer >/dev/null <<EOF
[Unit]
Description=Daily videoservice restart
[Timer]
OnCalendar=*-*-* 04:00:00
Persistent=true
[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now videoservice videoservice-restart.timer
sudo systemctl restart videoservice

echo "==> 7/7 Opening ports 80/443 and setting up HTTPS"
for p in 80 443; do
  sudo iptables -C INPUT -p tcp --dport $p -j ACCEPT 2>/dev/null \
    || sudo iptables -I INPUT 5 -m state --state NEW -p tcp --dport $p -j ACCEPT
done
sudo netfilter-persistent save

PUBLIC_IP="$(curl -s https://ifconfig.me || true)"
DEFAULT_DOMAIN="${PUBLIC_IP//./-}.sslip.io"
read -rp "Domain for the site [default: $DEFAULT_DOMAIN]: " DOMAIN
DOMAIN="${DOMAIN:-$DEFAULT_DOMAIN}"
sudo tee /etc/caddy/Caddyfile >/dev/null <<EOF
$DOMAIN {
    encode gzip
    reverse_proxy 127.0.0.1:$APP_PORT {
        transport http {
            read_timeout 10m
            write_timeout 10m
        }
    }
}
EOF
sudo systemctl reload caddy || sudo systemctl restart caddy

sleep 5
echo
echo "========================================================"
echo " Done!  Open:  https://$DOMAIN"
echo " Health check: https://$DOMAIN/healthz"
echo " Logs:         sudo journalctl -u videoservice -f"
echo "========================================================"
