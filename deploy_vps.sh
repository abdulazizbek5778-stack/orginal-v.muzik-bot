#!/usr/bin/env bash
set -euo pipefail

# Ubuntu 22.04 / 24.04 VPS uchun V.Muzik 24/7 o'rnatish skripti
APP_DIR="/opt/v.muzik"
REPO_URL="https://github.com/abdulazizbek5778-stack/orginal-v.muzik-bot.git"

echo "=== 1. Tizim paketlarini o'rnatish (Python, FFmpeg, Git) ==="
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip ffmpeg git

echo "=== 2. Loyiha fayllarini yuklash: $APP_DIR ==="
if [ -d "$APP_DIR/.git" ]; then
    cd "$APP_DIR"
    git pull --ff-only
elif [ -f "./bot.py" ] && [ "$(pwd)" != "$APP_DIR" ]; then
    sudo mkdir -p "$APP_DIR"
    sudo cp -r . "$APP_DIR/"
    sudo chown -R "$(id -u):$(id -g)" "$APP_DIR"
    cd "$APP_DIR"
else
    sudo mkdir -p "$APP_DIR"
    sudo chown -R "$(id -u):$(id -g)" "$APP_DIR"
    git clone "$REPO_URL" "$APP_DIR"
    cd "$APP_DIR"
fi

echo "=== 3. Virtual muhit va kutubxonalarni o'rnatish ==="
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "=== 4. .env sozlamalarini tekshirish ==="
if [ ! -f "$APP_DIR/.env" ]; then
    read -r -p "BOT_TOKEN ni kiriting: " INPUT_TOKEN
    read -r -p "ADMIN_IDS ni kiriting (Telegram ID ingiz): " INPUT_ADMIN
    cat > "$APP_DIR/.env" <<EOF
BOT_TOKEN=$INPUT_TOKEN
ADMIN_IDS=$INPUT_ADMIN
DB_PATH=bot_database.db
CACHE_TTL_SECONDS=600
RESULTS_PER_PAGE=6
EOF
    chmod 600 "$APP_DIR/.env"
    echo "✅ .env yaratildi"
fi

echo "=== 5. systemd 24/7 servisini yoqish ==="
sudo cp "$APP_DIR/vmuzik.service" /etc/systemd/system/vmuzik.service
sudo systemctl daemon-reload
sudo systemctl enable --now vmuzik
sudo systemctl restart vmuzik

echo ""
echo "✅ V.Muzik bot Ubuntu VPS da 24/7 ishga tushdi!"
sudo systemctl status vmuzik --no-pager -l | head -n 15
