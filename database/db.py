import aiosqlite


class Database:
    """Foydalanuvchilar tili va qo'shilgan musiqalarni SQLite bazasida saqlaydi."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    def _connect(self):
        return aiosqlite.connect(self.db_path, timeout=15.0)

    async def init(self) -> None:
        """Jadvallarni yaratadi va ko'p foydalanuvchi uchun WAL rejimini yoqadi."""
        async with self._connect() as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA synchronous=NORMAL")
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    language TEXT NOT NULL DEFAULT '',
                    first_name TEXT DEFAULT '',
                    username TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    requests_count INTEGER DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            # Mavjud jadval uchun yangi ustunlarni xavfsiz qo'shamiz
            async with db.execute("PRAGMA table_info(users)") as cur:
                existing_cols = {row[1] for row in await cur.fetchall()}
            migrations = {
                "first_name": "ALTER TABLE users ADD COLUMN first_name TEXT DEFAULT ''",
                "username": "ALTER TABLE users ADD COLUMN username TEXT DEFAULT ''",
                "created_at": "ALTER TABLE users ADD COLUMN created_at TIMESTAMP",
                "last_seen": "ALTER TABLE users ADD COLUMN last_seen TIMESTAMP",
                "requests_count": "ALTER TABLE users ADD COLUMN requests_count INTEGER DEFAULT 0",
            }
            for col, sql in migrations.items():
                if col not in existing_cols:
                    await db.execute(sql)
            await db.execute(
                "UPDATE users SET created_at = COALESCE(created_at, updated_at, CURRENT_TIMESTAMP), "
                "last_seen = COALESCE(last_seen, updated_at, CURRENT_TIMESTAMP)"
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS custom_tracks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    added_by INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS cached_audio (
                    cache_key TEXT PRIMARY KEY,
                    file_id TEXT NOT NULL,
                    duration INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS favorites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    duration INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, title, artist)
                )
                """
            )
            await db.commit()

    async def get_user_language(self, user_id: int) -> str | None:
        """Foydalanuvchi tanlagan tilni qaytaradi; tanlanmagan bo'lsa None."""
        async with self._connect() as db:
            async with db.execute(
                "SELECT language FROM users WHERE user_id = ?",
                (user_id,),
            ) as cursor:
                row = await cursor.fetchone()
                return row[0] if row and row[0] else None

    async def touch_user(
        self,
        user_id: int,
        first_name: str = "",
        username: str = "",
        count_request: bool = True,
    ) -> None:
        """Botga kirgan har bir foydalanuvchini bazaga qayd etadi va faolligini yangilaydi."""
        inc = 1 if count_request else 0
        async with self._connect() as db:
            await db.execute(
                """
                INSERT INTO users (
                    user_id, language, first_name, username,
                    created_at, last_seen, requests_count, updated_at
                )
                VALUES (?, '', ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    first_name = CASE WHEN excluded.first_name != '' THEN excluded.first_name ELSE users.first_name END,
                    username = CASE WHEN excluded.username != '' THEN excluded.username ELSE users.username END,
                    last_seen = CURRENT_TIMESTAMP,
                    requests_count = COALESCE(users.requests_count, 0) + ?
                """,
                (user_id, first_name, username, inc, inc),
            )
            await db.commit()

    async def get_stats(self) -> dict:
        """Bot foydalanuvchilari va faollik statistikasini qaytaradi."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            total_users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
            new_today = (
                await (
                    await db.execute(
                        "SELECT COUNT(*) FROM users WHERE date(COALESCE(created_at, updated_at)) = date('now')"
                    )
                ).fetchone()
            )[0]
            active_today = (
                await (
                    await db.execute(
                        "SELECT COUNT(*) FROM users WHERE date(COALESCE(last_seen, updated_at)) = date('now')"
                    )
                ).fetchone()
            )[0]
            active_7d = (
                await (
                    await db.execute(
                        "SELECT COUNT(*) FROM users WHERE datetime(COALESCE(last_seen, updated_at)) >= datetime('now', '-7 days')"
                    )
                ).fetchone()
            )[0]
            total_requests = (
                await (
                    await db.execute("SELECT COALESCE(SUM(requests_count), 0) FROM users")
                ).fetchone()
            )[0]
            cached_tracks = (
                await (await db.execute("SELECT COUNT(*) FROM cached_audio")).fetchone()
            )[0]
            custom_tracks = (
                await (await db.execute("SELECT COUNT(*) FROM custom_tracks")).fetchone()
            )[0]

            lang_counts = {"uz": 0, "ru": 0, "en": 0, "unset": 0}
            async with db.execute(
                "SELECT COALESCE(language, ''), COUNT(*) FROM users GROUP BY COALESCE(language, '')"
            ) as cur:
                for lang_code, cnt in await cur.fetchall():
                    if lang_code in ("uz", "ru", "en"):
                        lang_counts[lang_code] = cnt
                    else:
                        lang_counts["unset"] += cnt

            async with db.execute(
                """
                SELECT user_id, first_name, username, language,
                       COALESCE(last_seen, updated_at) AS last_seen,
                       COALESCE(requests_count, 0) AS requests_count
                FROM users
                ORDER BY datetime(COALESCE(last_seen, updated_at)) DESC, user_id DESC
                LIMIT 10
                """
            ) as cur:
                recent_users = [dict(r) for r in await cur.fetchall()]

            return {
                "total_users": total_users,
                "new_today": new_today,
                "active_today": active_today,
                "active_7d": active_7d,
                "total_requests": total_requests,
                "cached_tracks": cached_tracks,
                "custom_tracks": custom_tracks,
                "lang_counts": lang_counts,
                "recent_users": recent_users,
            }

    async def add_favorite(
        self,
        user_id: int,
        title: str,
        artist: str,
        file_id: str,
        duration: int | None = None,
    ) -> int:
        """Qo'shiqni foydalanuvchining sevimlilar ro'yxatiga saqlaydi."""
        async with self._connect() as db:
            cur = await db.execute(
                """
                INSERT INTO favorites (user_id, title, artist, file_id, duration)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, title, artist) DO UPDATE SET
                    file_id = excluded.file_id,
                    duration = COALESCE(excluded.duration, favorites.duration)
                """,
                (user_id, title.strip(), artist.strip(), file_id, duration),
            )
            await db.commit()
            return cur.lastrowid

    async def get_favorites(
        self, user_id: int, limit: int = 8, offset: int = 0
    ) -> tuple[list[dict], int]:
        """Foydalanuvchining sevimli qo'shiqlari ro'yxatini qaytaradi."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            total = (
                await (
                    await db.execute(
                        "SELECT COUNT(*) FROM favorites WHERE user_id = ?", (user_id,)
                    )
                ).fetchone()
            )[0]
            async with db.execute(
                """
                SELECT id, title, artist, file_id, duration
                FROM favorites
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit, offset),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()], total

    async def get_favorite(self, user_id: int, fav_id: int) -> dict | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, title, artist, file_id, duration FROM favorites WHERE id = ? AND user_id = ?",
                (fav_id, user_id),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def delete_favorite(self, user_id: int, fav_id: int) -> bool:
        async with self._connect() as db:
            cur = await db.execute(
                "DELETE FROM favorites WHERE id = ? AND user_id = ?",
                (fav_id, user_id),
            )
            await db.commit()
            return cur.rowcount > 0

    async def maintenance(self) -> None:
        """Uzoq muddatli barqarorlik uchun SQLite bazani optimallashtiradi."""
        async with self._connect() as db:
            await db.execute("PRAGMA optimize")
            await db.commit()

    async def set_user_language(self, user_id: int, language: str) -> None:
        """Foydalanuvchi tilini bazaga saqlaydi yoki yangilaydi."""
        async with self._connect() as db:
            await db.execute(
                """
                INSERT INTO users (user_id, language, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    language = excluded.language,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (user_id, language),
            )
            await db.commit()

    async def add_custom_track(
        self, title: str, artist: str, file_id: str, added_by: int
    ) -> int:
        """Yangi musiqani bazaga saqlaydi va uning ID sini qaytaradi."""
        async with self._connect() as db:
            cursor = await db.execute(
                """
                INSERT INTO custom_tracks (title, artist, file_id, added_by)
                VALUES (?, ?, ?, ?)
                """,
                (title, artist, file_id, added_by),
            )
            await db.commit()
            return cursor.lastrowid

    async def get_custom_tracks(
        self, limit: int = 8, offset: int = 0
    ) -> tuple[list[dict], int]:
        """Saqlangan musiqalar ro'yxatini va umumiy sonini qaytaradi."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT COUNT(*) FROM custom_tracks") as cur:
                total = (await cur.fetchone())[0]
            async with db.execute(
                """
                SELECT id, title, artist, file_id, added_by
                FROM custom_tracks
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
                return rows, total

    async def get_custom_track(self, track_id: int) -> dict | None:
        """ID bo'yicha bitta saqlangan musiqani qaytaradi."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, title, artist, file_id, added_by FROM custom_tracks WHERE id = ?",
                (track_id,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def delete_custom_track(self, track_id: int, user_id: int) -> bool:
        """Foydalanuvchi o'zi qo'shgan musiqani o'chiradi."""
        async with self._connect() as db:
            cur = await db.execute(
                "DELETE FROM custom_tracks WHERE id = ? AND added_by = ?",
                (track_id, user_id),
            )
            await db.commit()
            return cur.rowcount > 0

    async def search_custom_tracks(self, query: str, limit: int = 5) -> list[dict]:
        """Saqlangan musiqalar ichidan ijrochi yoki nom bo'yicha qidiradi."""
        pattern = f"%{query.strip()}%"
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT id, title, artist, file_id, added_by
                FROM custom_tracks
                WHERE title LIKE ? OR artist LIKE ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (pattern, pattern, limit),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def get_cached_audio(self, cache_key: str) -> tuple[str, int | None] | None:
        """Doimiy keshdan Telegram file_id va davomiylikni qaytaradi."""
        async with self._connect() as db:
            async with db.execute(
                "SELECT file_id, duration FROM cached_audio WHERE cache_key = ?",
                (cache_key,),
            ) as cur:
                row = await cur.fetchone()
                return (row[0], row[1]) if row else None

    async def save_cached_audio(
        self, cache_key: str, file_id: str, duration: int | None = None
    ) -> None:
        """Yuklangan audio file_id ni SQLite keshga saqlaydi."""
        async with self._connect() as db:
            await db.execute(
                """
                INSERT INTO cached_audio (cache_key, file_id, duration, created_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(cache_key) DO UPDATE SET
                    file_id = excluded.file_id,
                    duration = COALESCE(excluded.duration, cached_audio.duration),
                    created_at = CURRENT_TIMESTAMP
                """,
                (cache_key, file_id, duration),
            )
            await db.commit()
