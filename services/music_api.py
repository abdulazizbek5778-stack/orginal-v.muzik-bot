import asyncio
import base64
import html
import logging
import re
import time
import urllib.parse
from dataclasses import dataclass

import aiohttp
import yt_dlp

from config import Config
from .cache import TTLCache

logger = logging.getLogger(__name__)

# YouTube sarlavhalaridan keraksiz qo'shimchalarni tozalash uchun regex
_NOISE_PATTERNS = re.compile(
    r"\s*[\(\[]"
    r"(?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video|visualizer|clip|mv)"
    r"|lyrics?|audio|hd|4k|hq|explicit|premyera|new\s*clip|klip|qo'?shiq"
    r"|prod\.?[^\)\]]*|feat\.?[^\)\]]*)"
    r"[\)\]]",
    re.IGNORECASE,
)

# Musiqa bo'lmagan YouTube videolarini chiqarib tashlash uchun so'zlar
_NON_MUSIC_KEYWORDS = (
    "intervyu",
    "interview",
    "biografiya",
    "biography",
    "teledastur",
    "podkast",
    "podcast",
    "reaction",
    "reaksiya",
    "full concert",
    "konsert to'liq",
    "to'liq konsert",
    "parodiya",
    "parody",
    "1 hour",
    "10 hours",
    "megamix",
    "nonstop mix",
)


class MusicConfigError(Exception):
    """API kalitlari sozlanmaganida chiqadigan xato."""


class MusicAPIError(Exception):
    """Tashqi musiqa API bilan ishlashda yuzaga keladigan xato."""


@dataclass
class TrackInfo:
    """Qo'shiq haqidagi asosiy ma'lumotlar modeli."""
    title: str
    artist: str
    genre: str | None
    year: str | None
    album: str
    duration_str: str
    description: str | None
    listen_url: str
    preview_url: str | None = None
    artwork_url: str | None = None
    source_url: str | None = None
    duration_sec: int | None = None
    cached_file_id: str | None = None


class MusicAPIService:
    """Spotify, Last.fm, iTunes va YouTube orqali qo'shiq qidirish xizmati."""

    SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
    SPOTIFY_SEARCH_URL = "https://api.spotify.com/v1/search"
    SPOTIFY_ARTISTS_URL = "https://api.spotify.com/v1/artists"
    LASTFM_API_URL = "https://ws.audioscrobbler.com/2.0/"
    ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

    def __init__(self, config: Config) -> None:
        self.config = config
        self.cache = TTLCache(ttl_seconds=config.cache_ttl_seconds)
        self._spotify_token: str | None = None
        self._spotify_token_expires: float = 0.0
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=15)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        """HTTP sessiyani yopadi."""
        if self._session and not self._session.closed:
            await self._session.close()

    @staticmethod
    def _format_duration_ms(ms: int | None) -> str:
        if not ms or ms <= 0:
            return "—"
        return MusicAPIService._format_duration_sec(int(ms // 1000))

    @staticmethod
    def _format_duration_sec(sec: int | float | None) -> str:
        if not sec or sec <= 0:
            return "—"
        total_sec = int(sec)
        minutes, seconds = divmod(total_sec, 60)
        return f"{minutes}:{seconds:02d}"

    @staticmethod
    def _youtube_search_url(artist: str, title: str) -> str:
        q = urllib.parse.quote_plus(f"{artist} - {title}")
        return f"https://www.youtube.com/results?search_query={q}"

    def _has_spotify(self) -> bool:
        return bool(
            self.config.spotify_client_id
            and self.config.spotify_client_secret
            and not self.config.spotify_client_id.startswith("your_")
        )

    def _has_lastfm(self) -> bool:
        return bool(
            self.config.lastfm_api_key
            and not self.config.lastfm_api_key.startswith("your_")
        )

    async def _get_spotify_token(self) -> str:
        """Spotify Client Credentials tokenini oladi va keshlaydi."""
        if self._spotify_token and time.monotonic() < self._spotify_token_expires:
            return self._spotify_token

        session = await self._get_session()
        creds = f"{self.config.spotify_client_id}:{self.config.spotify_client_secret}"
        b64_creds = base64.b64encode(creds.encode()).decode()

        try:
            async with session.post(
                self.SPOTIFY_TOKEN_URL,
                headers={"Authorization": f"Basic {b64_creds}"},
                data={"grant_type": "client_credentials"},
            ) as resp:
                if resp.status != 200:
                    raise MusicAPIError(f"Spotify auth xatosi: HTTP {resp.status}")
                payload = await resp.json()
                self._spotify_token = payload["access_token"]
                expires_in = int(payload.get("expires_in", 3600))
                self._spotify_token_expires = time.monotonic() + expires_in - 60
                return self._spotify_token
        except aiohttp.ClientError as exc:
            raise MusicAPIError(f"Spotify ulanish xatosi: {exc}") from exc

    async def _fetch_spotify_artist_genres(
        self, token: str, artist_ids: list[str]
    ) -> dict[str, str]:
        """Bir nechta ijrochilarning janrlarini bitta batch so'rovda oladi."""
        if not artist_ids:
            return {}
        session = await self._get_session()
        genres_map: dict[str, str] = {}
        unique_ids = list(dict.fromkeys(artist_ids))[:50]

        try:
            async with session.get(
                self.SPOTIFY_ARTISTS_URL,
                headers={"Authorization": f"Bearer {token}"},
                params={"ids": ",".join(unique_ids)},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    for artist in data.get("artists", []) or []:
                        if not artist:
                            continue
                        genres = artist.get("genres") or []
                        if genres:
                            genres_map[artist["id"]] = ", ".join(g.title() for g in genres[:2])
        except aiohttp.ClientError:
            pass
        return genres_map

    async def _search_spotify(self, query: str, limit: int = 25) -> list[TrackInfo]:
        """Spotify API orqali qo'shiqlarni qidiradi."""
        token = await self._get_spotify_token()
        session = await self._get_session()

        try:
            async with session.get(
                self.SPOTIFY_SEARCH_URL,
                headers={"Authorization": f"Bearer {token}"},
                params={"q": query, "type": "track", "limit": limit},
            ) as resp:
                if resp.status != 200:
                    raise MusicAPIError(f"Spotify qidiruv xatosi: HTTP {resp.status}")
                data = await resp.json()
        except aiohttp.ClientError as exc:
            raise MusicAPIError(f"Spotify tarmoq xatosi: {exc}") from exc

        items = data.get("tracks", {}).get("items", [])
        if not items:
            return []

        artist_ids = [
            item["artists"][0]["id"]
            for item in items
            if item.get("artists") and item["artists"][0].get("id")
        ]
        genres_map = await self._fetch_spotify_artist_genres(token, artist_ids)

        results: list[TrackInfo] = []
        for item in items:
            artists = item.get("artists") or []
            artist_names = ", ".join(a.get("name", "") for a in artists if a.get("name")) or "Unknown"
            primary_artist_id = artists[0].get("id") if artists else None

            album_obj = item.get("album") or {}
            album_name = album_obj.get("name") or "Single"
            release_date = album_obj.get("release_date") or ""
            year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else None
            images = album_obj.get("images") or []
            artwork_url = images[0].get("url") if images else None

            duration_ms = item.get("duration_ms")
            duration_sec = int(duration_ms // 1000) if duration_ms else None
            spotify_url = (item.get("external_urls") or {}).get("spotify")
            listen_url = spotify_url or self._youtube_search_url(artist_names, item.get("name", ""))

            results.append(
                TrackInfo(
                    title=item.get("name", "Unknown"),
                    artist=artist_names,
                    genre=genres_map.get(primary_artist_id),
                    year=year,
                    album=album_name,
                    duration_str=self._format_duration_ms(duration_ms),
                    description=None,
                    listen_url=listen_url,
                    artwork_url=artwork_url,
                    duration_sec=duration_sec,
                )
            )
        return results

    async def _search_lastfm(self, query: str, limit: int = 20) -> list[TrackInfo]:
        """Last.fm API orqali qo'shiqlarni qidiradi."""
        session = await self._get_session()
        try:
            async with session.get(
                self.LASTFM_API_URL,
                params={
                    "method": "track.search",
                    "track": query,
                    "api_key": self.config.lastfm_api_key,
                    "format": "json",
                    "limit": limit,
                },
            ) as resp:
                if resp.status != 200:
                    raise MusicAPIError(f"Last.fm xatosi: HTTP {resp.status}")
                data = await resp.json()
        except aiohttp.ClientError as exc:
            raise MusicAPIError(f"Last.fm tarmoq xatosi: {exc}") from exc

        tracks = data.get("results", {}).get("trackmatches", {}).get("track", [])
        if not tracks:
            return []

        results: list[TrackInfo] = []
        for tr in tracks:
            title = tr.get("name", "Unknown")
            artist = tr.get("artist", "Unknown")
            genre = None
            description = None

            try:
                async with session.get(
                    self.LASTFM_API_URL,
                    params={
                        "method": "track.getInfo",
                        "artist": artist,
                        "track": title,
                        "api_key": self.config.lastfm_api_key,
                        "format": "json",
                    },
                ) as info_resp:
                    if info_resp.status == 200:
                        info_data = (await info_resp.json()).get("track", {})
                        tags = info_data.get("toptags", {}).get("tag", [])
                        if tags:
                            genre = ", ".join(t["name"].title() for t in tags[:2] if t.get("name"))
                        wiki = info_data.get("wiki", {}).get("summary", "")
                        if wiki:
                            clean = re.sub(r"<[^>]+>", "", html.unescape(wiki)).strip()
                            description = clean[:110] + ("..." if len(clean) > 110 else "")
            except aiohttp.ClientError:
                pass

            results.append(
                TrackInfo(
                    title=title,
                    artist=artist,
                    genre=genre,
                    year=None,
                    album="Single",
                    duration_str="—",
                    description=description,
                    listen_url=self._youtube_search_url(artist, title),
                )
            )
        return results

    async def _search_itunes(self, query: str, limit: int = 25) -> list[TrackInfo]:
        """iTunes Search API orqali qo'shiqlarni qidiradi (API kaliti talab qilmaydi)."""
        session = await self._get_session()
        try:
            async with session.get(
                self.ITUNES_SEARCH_URL,
                params={
                    "term": query,
                    "media": "music",
                    "entity": "song",
                    "limit": limit,
                },
            ) as resp:
                if resp.status != 200:
                    raise MusicAPIError(f"iTunes API xatosi: HTTP {resp.status}")
                data = await resp.json(content_type=None)
        except aiohttp.ClientError as exc:
            raise MusicAPIError(f"iTunes tarmoq xatosi: {exc}") from exc

        items = data.get("results", [])
        if not items:
            return []

        results: list[TrackInfo] = []
        for item in items:
            title = item.get("trackName") or "Unknown"
            artist = item.get("artistName") or "Unknown"
            genre = item.get("primaryGenreName")
            release_date = item.get("releaseDate") or ""
            year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else None
            album = item.get("collectionName") or "Single"
            duration_ms = item.get("trackTimeMillis")
            duration_sec = int(duration_ms // 1000) if duration_ms else None
            duration_str = self._format_duration_ms(duration_ms)
            listen_url = self._youtube_search_url(artist, title)
            preview_url = item.get("previewUrl")
            artwork = item.get("artworkUrl100")
            if artwork:
                artwork = artwork.replace("100x100bb", "250x250bb")

            results.append(
                TrackInfo(
                    title=title,
                    artist=artist,
                    genre=genre,
                    year=year,
                    album=album,
                    duration_str=duration_str,
                    description=None,
                    listen_url=listen_url,
                    preview_url=preview_url,
                    artwork_url=artwork,
                    duration_sec=duration_sec,
                )
            )
        return results

    @staticmethod
    def _parse_youtube_title(raw_title: str, uploader: str, query: str) -> tuple[str, str]:
        """YouTube sarlavhasidan toza (artist, title) ajratadi."""
        clean = _NOISE_PATTERNS.sub("", raw_title)
        # Hashtaglar va '| ...' / '// ...' dumlarini tozalaymiz
        clean = re.sub(r"#\S+", "", clean)
        clean = re.split(r"\s*(?:\||//)\s*", clean, maxsplit=1)[0]
        clean = re.sub(r"\s{2,}", " ", clean).strip(" -–—|")

        for sep in (" - ", " – ", " — "):
            if sep in clean:
                left, right = clean.split(sep, 1)
                left, right = left.strip(), right.strip()
                if left and right:
                    return left, right

        clean_uploader = re.sub(r"\s*-\s*Topic$", "", uploader, flags=re.IGNORECASE).strip()
        return clean_uploader or query.strip().title(), clean or raw_title

    def _search_youtube_sync(self, query: str, limit: int = 12) -> list[TrackInfo]:
        """yt-dlp orqali YouTube dan tezkor qidiruv (har qanday ijrochi uchun har xil qo'shiqlar)."""
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 10,
        }
        q_lower = query.lower()
        with yt_dlp.YoutubeDL(opts) as ydl:
            raw = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)

        entries = (raw or {}).get("entries") or []
        results: list[TrackInfo] = []
        for entry in entries:
            if not entry:
                continue
            vid_id = entry.get("id")
            if not vid_id:
                continue

            dur = entry.get("duration")
            # Qisqa Shorts (<45s) va juda uzun konsert/mikslarni (>15min) tashlaymiz
            if dur is not None and (dur < 45 or dur > 900):
                continue

            raw_title = entry.get("title") or "Unknown"
            raw_lower = raw_title.lower()
            if any(bad in raw_lower and bad not in q_lower for bad in _NON_MUSIC_KEYWORDS):
                continue

            uploader = entry.get("channel") or entry.get("uploader") or ""
            artist, title = self._parse_youtube_title(raw_title, uploader, query)
            video_url = entry.get("url") or f"https://www.youtube.com/watch?v={vid_id}"
            if not str(video_url).startswith("http"):
                video_url = f"https://www.youtube.com/watch?v={vid_id}"

            thumbs = entry.get("thumbnails") or []
            thumb_url = (thumbs[-1].get("url") if thumbs else None) or (
                f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"
            )
            dur_int = int(dur) if dur else None

            results.append(
                TrackInfo(
                    title=title,
                    artist=artist,
                    genre=None,
                    year=None,
                    album="YouTube",
                    duration_str=self._format_duration_sec(dur_int),
                    description=None,
                    listen_url=video_url,
                    artwork_url=thumb_url,
                    source_url=video_url,
                    duration_sec=dur_int,
                )
            )
        return results

    async def _search_youtube(self, query: str, limit: int = 12) -> list[TrackInfo]:
        """YouTube qidiruvini alohida threadda bajaradi."""
        try:
            return await asyncio.to_thread(self._search_youtube_sync, query, limit)
        except Exception as exc:
            logger.warning("YouTube qidiruv xatosi (%s): %s", query, exc)
            return []

    @staticmethod
    def _norm_title_key(title: str) -> str:
        """Bir xil qo'shiqning takroriy variantlarini aniqlash uchun normallashtirilgan kalit."""
        t_clean = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", "", title.lower())
        t_clean = re.sub(r"[^a-z0-9а-яёўқғҳ]+", "", t_clean)
        return t_clean or title.strip().lower()

    @staticmethod
    def _dedupe_and_rank(tracks: list[TrackInfo], query: str) -> list[TrackInfo]:
        """Takroriy qo'shiqlarni olib tashlab, har xil musiqalarni ijrochi mosligiga ko'ra tartiblaydi."""
        q_lower = query.strip().lower()
        q_tokens = [tok for tok in re.split(r"\s+", q_lower) if len(tok) >= 2]

        seen_pairs: set[tuple[str, str]] = set()
        seen_titles: set[str] = set()
        unique: list[TrackInfo] = []
        for tr in tracks:
            norm_t = MusicAPIService._norm_title_key(tr.title)
            pair = (tr.artist.strip().lower(), norm_t)
            if pair in seen_pairs:
                continue
            # Ijrochi bo'yicha qidiruvda bir xil nomdagi dublikatlarni ham kamaytiramiz
            if norm_t in seen_titles and (
                q_lower in tr.artist.lower() or any(tok in tr.artist.lower() for tok in q_tokens)
            ):
                continue
            seen_pairs.add(pair)
            seen_titles.add(norm_t)
            unique.append(tr)

        def relevance(tr: TrackInfo) -> int:
            artist_l = tr.artist.lower()
            title_l = tr.title.lower()
            score = 0
            if q_lower == artist_l or q_lower == title_l:
                score += 10
            elif q_lower in artist_l:
                score += 7
            elif q_tokens and all(tok in artist_l for tok in q_tokens):
                score += 6
            elif q_lower in title_l:
                score += 4
            elif q_tokens and all(tok in artist_l or tok in title_l for tok in q_tokens):
                score += 3
            # Boy metama'lumotli (janr/yil/albom muqovali) natijalarga yengil ustunlik
            if tr.genre or tr.year:
                score += 1
            return -score

        return sorted(unique, key=relevance)

    async def search_tracks(self, query: str) -> list[TrackInfo]:
        """
        Qo'shiqlarni keshdan yoki API'dan qidiradi.
        Har qanday ijrochi uchun har xil musiqalarni topish maqsadida
        API va YouTube natijalarini birgalikda qidirib birlashtiradi.
        """
        cached = self.cache.get(query)
        if cached is not None:
            return cached

        tracks: list[TrackInfo] = []
        last_error: Exception | None = None

        if self._has_spotify():
            try:
                tracks = await self._search_spotify(query)
            except MusicAPIError as exc:
                last_error = exc
                logger.warning("Spotify xatosi, zaxiraga o'tilmoqda: %s", exc)

        if not tracks and self._has_lastfm():
            try:
                tracks = await self._search_lastfm(query)
            except MusicAPIError as exc:
                last_error = exc
                logger.warning("Last.fm xatosi, zaxiraga o'tilmoqda: %s", exc)

        if not tracks:
            # iTunes va YouTube ni parallel qidiramiz — ham metadata, ham har xil mashhur treklar tez keladi
            itunes_task = self._search_itunes(query, limit=12)
            yt_task = self._search_youtube(query, limit=12)
            itunes_res, yt_res = await asyncio.gather(
                itunes_task, yt_task, return_exceptions=True
            )
            if isinstance(itunes_res, list):
                tracks.extend(itunes_res)
            elif isinstance(itunes_res, Exception):
                last_error = itunes_res
                logger.warning("iTunes xatosi: %s", itunes_res)
            if isinstance(yt_res, list):
                tracks.extend(yt_res)
        elif len(tracks) < 12:
            yt_tracks = await self._search_youtube(query, limit=20)
            tracks.extend(yt_tracks)

        if not tracks and last_error is not None:
            raise MusicAPIError(str(last_error))

        ranked = self._dedupe_and_rank(tracks, query)
        if ranked:
            self.cache.set(query, ranked)
        return ranked
