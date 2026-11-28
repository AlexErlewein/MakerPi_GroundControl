#!/bin/bash
# Let's Encrypt + nginx TLS termination for MakerPi GroundControl.
#
# Prerequisites:
#   - A publicly resolvable DNS name pointing at this device (letsencrypt_domain)
#   - Router forwarding ports 80 and 443 to this device
#   - letsencrypt_domain and letsencrypt_email filled in config/config.json
#
# Run ONCE on the server as root:
#   sudo bash scripts/setup-letsencrypt.sh
#
# nginx terminates TLS on 443 and proxies to uvicorn on 8000/8001.
# Renewal is handled by a systemd timer (twice daily via certbot renew).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
CONFIG_FILE="$PROJECT_DIR/config/config.json"
TEMPLATE="$PROJECT_DIR/config/nginx-letsencrypt.conf"
NGINX_CONF="/etc/nginx/sites-available/groundcontrol"
NGINX_ENABLED="/etc/nginx/sites-enabled/groundcontrol"
WEBROOT="/var/www/certbot"
RENEW_SERVICE="/etc/systemd/system/groundcontrol-cert-renew.service"
RENEW_TIMER="/etc/systemd/system/groundcontrol-cert-renew.timer"

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root:  sudo bash scripts/setup-letsencrypt.sh"
    exit 1
fi

cfg_value() {
    python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' \
        "$CONFIG_FILE" "$1"
}

DOMAIN=$(cfg_value letsencrypt_domain)
EMAIL=$(cfg_value letsencrypt_email)

if [ -z "$DOMAIN" ]; then
    echo "Set letsencrypt_domain in $CONFIG_FILE first (e.g. gc.example.com)."
    exit 1
fi
if [[ ! "$DOMAIN" =~ ^[A-Za-z0-9.-]+$ ]]; then
    echo "Invalid letsencrypt_domain: $DOMAIN"
    exit 1
fi
if [ -z "$EMAIL" ]; then
    echo "Set letsencrypt_email in $CONFIG_FILE first."
    exit 1
fi

echo "============================================================"
echo " GroundControl HTTPS (Let's Encrypt)"
echo "============================================================"
echo " Domain : $DOMAIN"
echo " Email  : $EMAIL"
echo " Webroot: $WEBROOT"
echo "============================================================"

# ── 1. Install nginx + certbot ────────────────────────────────────────────────
echo "[1/5] Installing nginx and certbot..."
apt-get update -qq
apt-get install -y nginx certbot

# ── 2. Bootstrap HTTP-only config so port 80 can serve ACME challenges ───────
echo "[2/5] Preparing ACME webroot and bootstrap nginx config..."
mkdir -p "$WEBROOT/.well-known/acme-challenge"
chown -R www-data:www-data "$WEBROOT"
chmod 755 "$WEBROOT" "$WEBROOT/.well-known" "$WEBROOT/.well-known/acme-challenge"

cat > "$NGINX_CONF" <<'EOF'
# Bootstrap config used only while obtaining the first certificate.
server {
    listen 80;
    listen [::]:80;
    server_name _;

    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
        return 301 https://$host$request_uri;
    }
}
EOF

rm -f /etc/nginx/sites-enabled/default
ln -sfn "$NGINX_CONF" "$NGINX_ENABLED"
nginx -t
systemctl enable nginx
systemctl restart nginx

# ── 3. Obtain the certificate ────────────────────────────────────────────────
echo "[3/5] Requesting certificate from Let's Encrypt..."
if [ ! -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]; then
    certbot certonly --webroot -w "$WEBROOT" -d "$DOMAIN" \
        --email "$EMAIL" --agree-tos --non-interactive --keep-until-expiring
else
    echo "  Certificate for $DOMAIN already exists; skipping issuance."
fi

# ── 4. Install final TLS config ──────────────────────────────────────────────
echo "[4/5] Installing nginx TLS config..."
sed "s|__DOMAIN__|$DOMAIN|g" "$TEMPLATE" > "$NGINX_CONF"
nginx -t
systemctl reload nginx

# Keep the URLs used in emails in sync with the public hostname.
python3 - "$CONFIG_FILE" "https://$DOMAIN" <<'PY'
import json, sys
path, url = sys.argv[1], sys.argv[2]
cfg = json.load(open(path))
cfg["public_base_url"] = url
open(path, "w").write(json.dumps(cfg, indent=4, ensure_ascii=False) + "\n")
PY

# ── 5. Auto-renewal ──────────────────────────────────────────────────────────
echo "[5/5] Setting up renewal timer..."
systemctl disable --now certbot.timer 2>/dev/null || true

cat > "$RENEW_SERVICE" << EOF
[Unit]
Description=Renew GroundControl Let's Encrypt certificate
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/certbot renew --webroot -w $WEBROOT --quiet --deploy-hook "/usr/bin/systemctl reload nginx"
EOF

cat > "$RENEW_TIMER" << EOF
[Unit]
Description=Check for GroundControl certificate renewal twice daily

[Timer]
OnCalendar=*-*-* 03:00,15:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now groundcontrol-cert-renew.timer

echo ""
echo "============================================================"
echo -e " HTTPS setup complete"
echo "============================================================"
echo " Dashboard: https://$DOMAIN/"
echo " Docs:      https://$DOMAIN/docs/"
echo " HTTP on port 80 redirects to HTTPS."
echo ""
echo " Check renewal:  systemctl status groundcontrol-cert-renew.timer"
echo " Certbot logs:   sudo journalctl -u certbot -f"
echo " Nginx logs:     sudo journalctl -u nginx -f"
