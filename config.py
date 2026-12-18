import os
from dataclasses import dataclass
from dotenv import load_dotenv

# .env faylidan muhit o'zgaruvchilarini yuklash
load_dotenv()


@dataclass(frozen=True)
class Config:
    """Bot va API sozlamalari."""
    bot_token: str
    spotify_client_id: str
    spotify_client_secret: str
    lastfm_api_key: str
    db_path: str
    cache_ttl_seconds: int
    results_per_page: int
    admin_ids: tuple[int, ...] = ()


def _parse_admin_ids() -> tuple[int, ...]:
    raw = os.getenv("ADMIN_IDS", "") or os.getenv("ADMIN_ID", "")
    ids: list[int] = []
    for part in raw.split(","):
        p = part.strip()
        if p.isdigit():
            ids.append(int(p))
    return tuple(dict.fromkeys(ids))


def load_config() -> Config:
    """Sozlamalarni tekshirib, Config obyektini qaytaradi."""
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token or bot_token == "YOUR_BOT_TOKEN_HERE":
        raise ValueError("BOT_TOKEN .env faylida ko'rsatilmagan!")

    return Config(
        bot_token=bot_token,
        spotify_client_id=os.getenv("SPOTIFY_CLIENT_ID", "").strip(),
        spotify_client_secret=os.getenv("SPOTIFY_CLIENT_SECRET", "").strip(),
        lastfm_api_key=os.getenv("LASTFM_API_KEY", "").strip(),
        db_path=os.getenv("DB_PATH", "bot_database.db").strip(),
        cache_ttl_seconds=int(os.getenv("CACHE_TTL_SECONDS", "600")),  # 10 daqiqa
        results_per_page=max(5, min(10, int(os.getenv("RESULTS_PER_PAGE", "6")))),
        admin_ids=_parse_admin_ids(),
    )
