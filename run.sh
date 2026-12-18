#!/bin/bash
# ════════════════════════════════════════
#   V.Muzik Bot  —  Ishga tushirish
# ════════════════════════════════════════

echo ""
echo "  🎵  V.MUZIK BOT v2.0"
echo "  ━━━━━━━━━━━━━━━━━━━━━━"

# .env faylni yuklash
if [ -f .env ]; then
    set -a
    source .env
    set +a
    echo "  ✅ .env yuklandi"
else
    echo "  ⚠️  .env topilmadi — .env.example dan nusxa oling:"
    echo "     cp .env.example .env && nano .env"
fi

# Token tekshirish
if [ -z "$BOT_TOKEN" ] || [ "$BOT_TOKEN" = "YOUR_BOT_TOKEN_HERE" ]; then
    echo ""
    echo "  ❌ BOT_TOKEN kiritilmagan!"
    echo "  1. nano .env"
    echo "  2. BOT_TOKEN=... qatorini to'ldiring"
    echo ""
    exit 1
fi

# Admin ID tekshirish
if [ -z "$ADMIN_IDS" ] && [ -z "$ADMIN_ID" ]; then
    echo "  ⚠️  ADMIN_IDS kiritilmagan (ixtiyoriy)"
fi

echo "  🚀 Bot ishga tushmoqda..."
echo ""
if [ -x "./venv/bin/python" ]; then
    ./venv/bin/python bot.py
else
    python3 bot.py
fi
